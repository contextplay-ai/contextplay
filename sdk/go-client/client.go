// Package contextplay provides an authenticated remote client for ContextPlay project APIs.
package contextplay

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const (
	maxResponseBytes = 32 * 1024 * 1024
	contractHeader   = "X-ContextPlay-Contract"
	kitContract      = "kit-v1"
	signatureHeader  = "X-ContextPlay-Signature"
)

var (
	// ErrInvalidURL indicates the origin is invalid or unsafe.
	ErrInvalidURL = errors.New("contextplay: invalid base URL")
	// ErrScopeMissing indicates the request has no project and credential context.
	ErrScopeMissing = errors.New("contextplay: request scope is required")
	// ErrInvalidScope indicates project or bearer credentials cannot be represented safely.
	ErrInvalidScope = errors.New("contextplay: invalid request scope")
	// ErrInvalidRequest indicates an invalid path, method, or header.
	ErrInvalidRequest = errors.New("contextplay: invalid request")
	// ErrTransport is a sanitized network or response-read failure.
	ErrTransport = errors.New("contextplay: HTTP transport failed")
	// ErrResponseTooLarge indicates the server body exceeded the configured client bound.
	ErrResponseTooLarge = errors.New("contextplay: HTTP response exceeds size limit")
	// ErrProtocol indicates a successful response outside the operation contract.
	ErrProtocol = errors.New("contextplay: HTTP response does not match the operation contract")
)

// HTTPError reports a server error without embedding a URL, headers or body.
type HTTPError struct {
	Status int
}

func (e *HTTPError) Error() string {
	return fmt.Sprintf("contextplay: unexpected HTTP status %d", e.Status)
}

// Response retains the status, bounded raw body, ETag and detached kit signature.
type Response struct {
	Status    int
	Body      []byte
	ETag      string
	Signature string
}

// Client stores only transport configuration and is safe for concurrent requests.
type Client struct {
	base url.URL
	http *http.Client
}

type requestScope struct {
	client  *Client
	project string
	token   string
}

type scopeKey struct{}

// WithScope attaches the project and bearer token to this context and its children for c.
// An absent or invalid scope causes a request to fail before network access.
func (c *Client) WithScope(ctx context.Context, project, token string) context.Context {
	if ctx == nil {
		return nil
	}
	return context.WithValue(ctx, scopeKey{}, requestScope{client: c, project: project, token: token})
}

func (c *Client) referenceProject(ctx context.Context) bool {
	if c == nil || ctx == nil {
		return false
	}
	scope, ok := ctx.Value(scopeKey{}).(requestScope)
	return ok && scope.client == c && validReferenceSegment.MatchString(scope.project)
}

// New creates a direct client for an HTTPS base URL or loopback HTTP.
// Redirects are returned as responses.
func New(baseURL string) (*Client, error) {
	base, err := parseBase(baseURL)
	if err != nil {
		return nil, err
	}
	dialer := &net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}
	dial := dialer.DialContext
	if base.Scheme == "http" {
		dial = loopbackDial(dialer)
	}
	transport := &http.Transport{
		DialContext:            dial,
		ForceAttemptHTTP2:      true,
		MaxIdleConns:           64,
		MaxIdleConnsPerHost:    32,
		IdleConnTimeout:        90 * time.Second,
		TLSHandshakeTimeout:    5 * time.Second,
		ResponseHeaderTimeout:  10 * time.Second,
		MaxResponseHeaderBytes: 64 * 1024,
		DisableCompression:     true,
	}
	return &Client{
		base: base,
		http: &http.Client{
			Transport: transport,
			Timeout:   30 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}, nil
}

func parseBase(raw string) (url.URL, error) {
	invalid := url.URL{}
	if len(raw) > 2048 || strings.ContainsAny(raw, "?#%\\") || strings.TrimSpace(raw) != raw {
		return invalid, ErrInvalidURL
	}
	base, err := url.Parse(raw)
	if err != nil || base.Host == "" || base.User != nil || base.Opaque != "" {
		return invalid, ErrInvalidURL
	}
	host := base.Hostname()
	port := base.Port()
	rendered := host
	if strings.Contains(host, ":") {
		rendered = "[" + host + "]"
	}
	if port != "" {
		portNumber, err := strconv.ParseUint(port, 10, 16)
		if err != nil || portNumber == 0 {
			return invalid, ErrInvalidURL
		}
		rendered += ":" + port
	}
	ip, ipErr := netip.ParseAddr(host)
	if rendered != base.Host || (ipErr != nil && !dnsName(host)) {
		return invalid, ErrInvalidURL
	}

	switch base.Scheme {
	case "https":
	case "http":
		if !(ipErr == nil && ip.Unmap().IsLoopback()) && !isLocalhost(host) {
			return invalid, ErrInvalidURL
		}
	default:
		return invalid, ErrInvalidURL
	}
	if base.Path != "" && base.Path != "/" {
		return invalid, ErrInvalidURL
	}
	base.Path = ""
	return *base, nil
}

func isLocalhost(host string) bool {
	return strings.EqualFold(strings.TrimSuffix(host, "."), "localhost")
}

func dnsName(host string) bool {
	name := strings.TrimSuffix(host, ".")
	if len(name) == 0 || len(name) > 253 {
		return false
	}
	for _, label := range strings.Split(name, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for i := 0; i < len(label); i++ {
			if !alphanumeric(label[i]) && label[i] != '-' {
				return false
			}
		}
	}
	return true
}

func loopbackDial(dialer *net.Dialer) func(context.Context, string, string) (net.Conn, error) {
	return func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil {
			return nil, ErrTransport
		}
		ip, err := netip.ParseAddr(host)
		if err == nil && ip.Unmap().IsLoopback() {
			return dialer.DialContext(ctx, network, net.JoinHostPort(ip.Unmap().String(), port))
		}
		if !isLocalhost(host) {
			return nil, ErrTransport
		}
		ips, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
		if err != nil {
			return nil, ErrTransport
		}
		for _, candidate := range ips {
			if !candidate.Unmap().IsLoopback() {
				continue
			}
			connection, err := dialer.DialContext(ctx, network, net.JoinHostPort(candidate.Unmap().String(), port))
			if err == nil {
				return connection, nil
			}
		}
		return nil, ErrTransport
	}
}

func alphanumeric(value byte) bool {
	return value >= 'a' && value <= 'z' || value >= 'A' && value <= 'Z' ||
		value >= '0' && value <= '9'
}

func segment(value string, allowColon bool) bool {
	if len(value) == 0 || len(value) > 128 || value == "." || value == ".." {
		return false
	}
	for i := 0; i < len(value); i++ {
		char := value[i]
		if !alphanumeric(char) && char != '_' && char != '-' && char != '.' && !(allowColon && char == ':') {
			return false
		}
	}
	return true
}

func bearer(token string) bool {
	if len(token) == 0 || len(token) > 8192 {
		return false
	}
	value := strings.TrimRight(token, "=")
	if value == "" {
		return false
	}
	for i := 0; i < len(value); i++ {
		if !alphanumeric(value[i]) && !strings.ContainsRune("-._~+/", rune(value[i])) {
			return false
		}
	}
	return true
}

func validKey(key string) bool {
	if len(key) > 128 {
		return false
	}
	for i := 0; i < len(key); i++ {
		if key[i] < 33 || key[i] > 126 {
			return false
		}
	}
	return true
}

func validMatch(value string) bool {
	if value == "" {
		return true
	}
	if len(value) > 128 {
		return false
	}
	if len(value) >= 2 && value[0] == '"' && value[len(value)-1] == '"' {
		opaque := value[1 : len(value)-1]
		if len(opaque) == 0 {
			return false
		}
		for i := 0; i < len(opaque); i++ {
			if opaque[i] < 33 || opaque[i] > 126 || opaque[i] == '"' {
				return false
			}
		}
		return true
	}
	if len(value) == 0 || len(value) > 20 {
		return false
	}
	for i := 0; i < len(value); i++ {
		if value[i] < '0' || value[i] > '9' {
			return false
		}
	}
	_, err := strconv.ParseUint(value, 10, 64)
	return err == nil
}

func (c *Client) do(ctx context.Context, method string, path []string, body []byte, key, ifMatch string, kit bool, statuses ...int) (Response, error) {
	if c == nil || c.http == nil {
		return Response{}, ErrInvalidURL
	}
	if ctx == nil {
		return Response{}, ErrScopeMissing
	}
	scope, ok := ctx.Value(scopeKey{}).(requestScope)
	if !ok {
		return Response{}, ErrScopeMissing
	}
	if scope.client != c || !segment(scope.project, false) || !bearer(scope.token) {
		return Response{}, ErrInvalidScope
	}
	if (method != http.MethodGet && method != http.MethodPost) ||
		(method == http.MethodGet && body != nil) ||
		len(path) == 0 || len(path) > 32 || !validKey(key) || !validMatch(ifMatch) {
		return Response{}, ErrInvalidRequest
	}
	for _, part := range path {
		if !segment(part, true) {
			return Response{}, ErrInvalidRequest
		}
	}
	destination := c.base
	destination.Path += "/v1/projects/" + scope.project + "/" + strings.Join(path, "/")
	req, err := http.NewRequestWithContext(ctx, method, destination.String(), bytes.NewReader(bytes.Clone(body)))
	if err != nil {
		return Response{}, ErrInvalidRequest
	}
	req.Header.Set("Authorization", "Bearer "+scope.token)
	req.Header.Set("Accept", "application/json")
	if kit {
		req.Header.Set(contractHeader, kitContract)
	}
	if method == http.MethodPost {
		// Prevent the transport from replaying a write after an ambiguous failure.
		req.GetBody = nil
		req.Header.Set("Content-Type", "application/json")
	}
	if key != "" {
		req.Header.Set("Idempotency-Key", key)
	}
	if ifMatch != "" {
		req.Header.Set("If-Match", ifMatch)
	}

	raw, err := c.http.Do(req)
	if err != nil {
		return Response{}, transportError(ctx, err)
	}
	defer raw.Body.Close()
	if kit && raw.StatusCode >= 200 && raw.StatusCode < 300 {
		profile := raw.Header.Values(contractHeader)
		if len(profile) != 1 || profile[0] != kitContract {
			return Response{}, ErrProtocol
		}
	}
	response := Response{Status: raw.StatusCode, ETag: raw.Header.Get("ETag")}
	if kit {
		if tags := raw.Header.Values("ETag"); len(tags) != 1 {
			response.ETag = ""
		}
		if signatures := raw.Header.Values(signatureHeader); len(signatures) == 1 {
			response.Signature = signatures[0]
		}
	}
	if raw.ContentLength > maxResponseBytes {
		return response, ErrResponseTooLarge
	}
	content, err := io.ReadAll(io.LimitReader(raw.Body, maxResponseBytes+1))
	if err != nil {
		return response, transportError(ctx, err)
	}
	if len(content) > maxResponseBytes {
		return response, ErrResponseTooLarge
	}
	response.Body = content
	for _, status := range statuses {
		if status == response.Status {
			return response, nil
		}
	}
	if response.Status >= 200 && response.Status < 300 {
		return response, ErrProtocol
	}
	return response, &HTTPError{Status: response.Status}
}

func transportError(ctx context.Context, original error) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	var timedOut net.Error
	if errors.Is(original, context.DeadlineExceeded) ||
		(errors.As(original, &timedOut) && timedOut.Timeout()) {
		return context.DeadlineExceeded
	}
	return ErrTransport
}
