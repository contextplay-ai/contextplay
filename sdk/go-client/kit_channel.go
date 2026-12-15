package contextplay

import (
	"crypto/ed25519"
	"encoding/base64"
	"errors"
	"regexp"
	"strconv"
)

const kitChannelDomain = "ContextPlay\x00kit-channel\x00v1\x00"

var kitChannelBody = regexp.MustCompile(`^\{"channel":"production","generation":([1-9][0-9]{0,19}),"manifest":"[a-f0-9]{64}"\}$`)

// ErrKitSignature indicates that the channel does not verify against the pinned identity.
var ErrKitSignature = errors.New("contextplay: kit channel signature verification failed")

// VerifyKitChannel verifies the canonical channel body and strong generation ETag
// against a caller-pinned raw Ed25519 public key and independently expected scope.
// The result authenticates the response, but does not establish its freshness.
func (r Response) VerifyKitChannel(publicKey ed25519.PublicKey, tenant, project string) error {
	if r.Status != 200 || len(publicKey) != ed25519.PublicKeySize ||
		!segment(tenant, false) || !validReferenceSegment.MatchString(project) ||
		len(r.Body) > 160 || len(r.Signature) != base64.StdEncoding.EncodedLen(ed25519.SignatureSize) {
		return ErrKitSignature
	}
	fields := kitChannelBody.FindSubmatch(r.Body)
	if fields == nil {
		return ErrKitSignature
	}
	generation := string(fields[1])
	if _, err := strconv.ParseUint(generation, 10, 64); err != nil ||
		r.ETag != "\"generation-"+generation+"\"" {
		return ErrKitSignature
	}
	signature, err := base64.StdEncoding.Strict().DecodeString(r.Signature)
	if err != nil || len(signature) != ed25519.SignatureSize ||
		base64.StdEncoding.EncodeToString(signature) != r.Signature {
		return ErrKitSignature
	}
	message := kitChannelDomain + "[\"" + tenant + "\",\"" + project + "\"," + string(r.Body) + "]"
	if !ed25519.Verify(publicKey, []byte(message), signature) {
		return ErrKitSignature
	}
	return nil
}
