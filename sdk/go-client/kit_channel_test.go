package contextplay

import (
	"context"
	"crypto/ed25519"
	"encoding/base64"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestVerifyKitChannel(t *testing.T) {
	key := ed25519.NewKeyFromSeed(make([]byte, ed25519.SeedSize))
	public := key.Public().(ed25519.PublicKey)
	body := `{"channel":"production","generation":3,"manifest":"` + strings.Repeat("a", 64) + `"}`
	message := kitChannelDomain + `["tenant.a","studio",` + body + `]`
	signature := base64.StdEncoding.EncodeToString(ed25519.Sign(key, []byte(message)))
	tag := `"generation-3"`
	for _, mode := range []string{"valid", "no signature", "duplicate signature", "duplicate tag", "weak tag", "altered body", "noncanonical body"} {
		t.Run(mode, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get(contractHeader) != kitContract {
					t.Error("missing kit header")
				}
				w.Header().Set(contractHeader, kitContract)
				w.Header().Set("ETag", tag)
				if mode != "no signature" {
					w.Header().Set(signatureHeader, signature)
				}
				response := body
				switch mode {
				case "duplicate signature":
					w.Header().Add(signatureHeader, signature)
				case "duplicate tag":
					w.Header().Add("ETag", tag)
				case "weak tag":
					w.Header().Set("ETag", "W/"+tag)
				case "altered body":
					response = strings.Replace(body, strings.Repeat("a", 64), strings.Repeat("b", 64), 1)
				case "noncanonical body":
					response += "\n"
				}
				io.WriteString(w, response)
			}))
			defer server.Close()
			client := testClient(t, server.URL)
			response, err := client.ReferenceChannel(client.WithScope(context.Background(), "studio", "fixture-key"), "production")
			if err != nil {
				t.Fatal(err)
			}
			err = response.VerifyKitChannel(public, "tenant.a", "studio")
			if mode == "valid" {
				if err != nil || response.Signature != signature {
					t.Fatal("valid detached signature not preserved and verified", err)
				}
				for _, scope := range [][2]string{{"tenant.b", "studio"}, {"tenant.a", "other"}, {"tenant\"a", "studio"}} {
					if !errors.Is(response.VerifyKitChannel(public, scope[0], scope[1]), ErrKitSignature) {
						t.Fatal("unexpected scope was accepted")
					}
				}
			} else if !errors.Is(err, ErrKitSignature) {
				t.Fatal("unauthenticated response was accepted")
			}
		})
	}
}
