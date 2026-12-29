// SPDX-License-Identifier: MIT

package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/mldsa"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"path/filepath"
	"strings"
)

// signatureName is the file name of the two detached signatures.
const signatureName = manifestName + ".sig"

// edLabel starts the first line of every key and signature file.
const edLabel = "ed25519:"

// mlLabel starts the second line of every key and signature file.
const mlLabel = "ml-dsa-65:"

// mlSeedSize is the size of an ML-DSA private seed in bytes.
const mlSeedSize = 32

// mlPublicKeySize is the size of an ML-DSA-65 public key in bytes.
const mlPublicKeySize = 1952

// mlSignatureSize is the size of an ML-DSA-65 signature in bytes.
const mlSignatureSize = 3309

// maxPairSize bounds the text of a pair. The longest one has 4520 bytes.
const maxPairSize = 8 << 10

// pair holds one raw value for each algorithm. Private seeds, public keys and
// signatures all use the same text format.
type pair struct {
	// ed is the Ed25519 value.
	ed []byte

	// ml is the ML-DSA-65 value.
	ml []byte
}

// encode returns the only valid text of a pair.
func (p pair) encode() []byte {
	encoding := base64.StdEncoding
	return []byte(edLabel + encoding.EncodeToString(p.ed) + "\n" +
		mlLabel + encoding.EncodeToString(p.ml) + "\n")
}

// decodePair accepts only the exact bytes that encode produces for two values
// of the given sizes. Its error never contains any input, which can be secret.
func decodePair(data []byte, edSize, mlSize int) (pair, error) {
	edLine, mlLine, _ := strings.Cut(string(data), "\n")
	ed, edErr := base64.StdEncoding.DecodeString(strings.TrimPrefix(edLine, edLabel))
	ml, mlErr := base64.StdEncoding.DecodeString(strings.TrimPrefix(mlLine, mlLabel))
	p := pair{ed, ml}

	// The decoder ignores line breaks and unused bits, and the labels are still
	// unchecked. The comparison rejects every such difference.
	if edErr != nil || mlErr != nil || len(ed) != edSize || len(ml) != mlSize ||
		!bytes.Equal(p.encode(), data) {
		return pair{}, fmt.Errorf("expected exactly two lines, %sBASE64 with %d bytes and %sBASE64 with %d bytes",
			edLabel, edSize, mlLabel, mlSize)
	}
	return p, nil
}

// publicKeys holds the two trusted keys. A release needs a valid signature
// from each of them.
type publicKeys struct {
	// ed is the Ed25519 key.
	ed ed25519.PublicKey

	// ml is the ML-DSA-65 key.
	ml *mldsa.PublicKey
}

// readPublicKeys reads a public key file from a trusted source.
func readPublicKeys(path string) (*publicKeys, error) {
	if path == "" {
		return nil, errors.New("-public-key needs the path of a trusted key file")
	}
	data, err := readSmall(path, maxPairSize)
	if err != nil {
		return nil, err
	}
	p, err := decodePair(data, ed25519.PublicKeySize, mlPublicKeySize)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	ml, err := mldsa.NewPublicKey(mldsa.MLDSA65(), p.ml)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return &publicKeys{p.ed, ml}, nil
}

// verify requires both signatures over the exact data.
func (k *publicKeys) verify(data, signature []byte) error {
	p, err := decodePair(signature, ed25519.SignatureSize, mlSignatureSize)
	if err != nil {
		return fmt.Errorf("%s: %w", signatureName, err)
	}
	if !ed25519.Verify(k.ed, data, p.ed) {
		return errors.New("verify signature: invalid Ed25519 signature")
	}

	// The zero options select pure ML-DSA with an empty context.
	if err := mldsa.Verify(k.ml, data, p.ml, &mldsa.Options{}); err != nil {
		return fmt.Errorf("verify signature: ML-DSA-65: %w", err)
	}
	return nil
}

// signer holds the two private keys in memory for one command.
type signer struct {
	// ed is the Ed25519 key.
	ed ed25519.PrivateKey

	// ml is the ML-DSA-65 key.
	ml *mldsa.PrivateKey
}

// readSigner derives both private keys from a pair of seeds. A truncated read
// of a longer input is never a valid pair.
func readSigner(stdin io.Reader) (signer, error) {
	data, err := io.ReadAll(io.LimitReader(stdin, maxPairSize))
	if err != nil {
		return signer{}, fmt.Errorf("read private seeds: %w", err)
	}
	seeds, err := decodePair(data, ed25519.SeedSize, mlSeedSize)
	if err != nil {
		return signer{}, fmt.Errorf("private seeds on stdin: %w", err)
	}
	ml, err := mldsa.NewPrivateKey(mldsa.MLDSA65(), seeds.ml)
	if err != nil {
		return signer{}, fmt.Errorf("derive ML-DSA-65 key: %w", err)
	}
	return signer{ed25519.NewKeyFromSeed(seeds.ed), ml}, nil
}

// public returns the content of the public key file.
func (s signer) public() []byte {
	return pair{s.ed.Public().(ed25519.PublicKey), s.ml.PublicKey().Bytes()}.encode()
}

// sign returns the content of the signature file for some data.
func (s signer) sign(data []byte) ([]byte, error) {
	// The zero options select pure ML-DSA with an empty context.
	ml, err := s.ml.Sign(rand.Reader, data, &mldsa.Options{})
	if err != nil {
		return nil, fmt.Errorf("sign with ML-DSA-65: %w", err)
	}
	return pair{ed25519.Sign(s.ed, data), ml}.encode(), nil
}

// writePublic derives the public key file from the seeds on stdin.
func writePublic(out string, stdin io.Reader) error {
	s, err := readSigner(stdin)
	if err != nil {
		return err
	}
	data := s.public()
	_, err = copyNew(out, bytes.NewReader(data), int64(len(data)))
	return err
}

// signRelease signs an approved manifest with the seeds on stdin. It never
// replaces a signature.
func signRelease(dir, key, approved string, stdin io.Reader) error {
	// Check the approved bytes before reading any secret.
	data, err := readSmall(filepath.Join(dir, manifestName), maxManifestSize)
	if err != nil {
		return err
	}
	if sum := fmt.Sprintf("%x", sha256.Sum256(data)); sum != approved {
		return fmt.Errorf("%s has digest %s, but %q was approved", manifestName, sum, approved)
	}
	if _, err := decodeManifest(data); err != nil {
		return fmt.Errorf("%s: %w", manifestName, err)
	}

	// Both seeds must belong to the keys that hosts trust. Equal text also
	// proves that the public key file is valid.
	trusted, err := readSmall(key, maxPairSize)
	if err != nil {
		return err
	}
	s, err := readSigner(stdin)
	if err != nil {
		return err
	}
	if !bytes.Equal(s.public(), trusted) {
		return fmt.Errorf("the private seeds do not match both keys in %s", key)
	}

	// Sign the bytes in memory, which are the ones that were checked.
	signature, err := s.sign(data)
	if err != nil {
		return err
	}
	_, err = copyNew(filepath.Join(dir, signatureName), bytes.NewReader(signature), int64(len(signature)))
	return err
}
