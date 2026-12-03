package app

// Monero encodings the ledger decodes itself, so its rules don't depend on a node:
// Monero's block base58, standard addresses, and reserve proofs (to read their key
// images). None of this checks signatures; monero-wallet-rpc does that (verify.go).

import (
	"bytes"
	"encoding/hex"
	"errors"
	"fmt"
	"math/big"
	"strings"

	"golang.org/x/crypto/sha3"
)

const b58Alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

// Monero base58 encodes 8-byte blocks as 11 characters; a final shorter block of n bytes
// takes b58BlockLen[n] characters.
var b58BlockLen = [9]int{0, 2, 3, 5, 6, 7, 9, 10, 11}

var b58Index = func() (m [256]int) {
	for i := range m {
		m[i] = -1
	}
	for i, c := range b58Alphabet {
		m[c] = i
	}
	return
}()

// Base58Decode decodes Monero's block base58 (not Bitcoin's).
func Base58Decode(s string) ([]byte, error) {
	var out []byte
	for len(s) > 0 {
		n := 11
		if len(s) < n {
			n = len(s)
		}
		size := -1
		for i, l := range b58BlockLen {
			if l == n {
				size = i
			}
		}
		if size <= 0 {
			return nil, errors.New("bad base58 length")
		}
		v := new(big.Int)
		for _, c := range []byte(s[:n]) {
			d := b58Index[c]
			if d < 0 {
				return nil, fmt.Errorf("bad base58 character %q", c)
			}
			v.Mul(v, big.NewInt(58)).Add(v, big.NewInt(int64(d)))
		}
		if v.BitLen() > 8*size {
			return nil, errors.New("base58 block overflow")
		}
		block := make([]byte, size)
		v.FillBytes(block)
		out = append(out, block...)
		s = s[n:]
	}
	return out, nil
}

// Address network bytes: primary, subaddress, integrated. Reserve proofs and wallet
// signatures are checked against a primary address, so contributors use their primary
// address.
var addressPrefixes = map[string][3]uint64{
	"mainnet":  {18, 42, 19},
	"stagenet": {24, 36, 25},
	"testnet":  {53, 63, 54},
}

func keccak(b []byte) []byte {
	h := sha3.NewLegacyKeccak256()
	h.Write(b)
	return h.Sum(nil)
}

// ValidateAddress checks a primary address for the given network: prefix, length and
// checksum.
func ValidateAddress(addr, network string) error {
	want, ok := addressPrefixes[network]
	if !ok {
		return fmt.Errorf("unknown Monero network %q", network)
	}
	raw, err := Base58Decode(addr)
	if err != nil {
		return fmt.Errorf("address: %w", err)
	}
	prefix, n := uvarint(raw)
	if n <= 0 || len(raw) < n+4 {
		return errors.New("address: bad encoding")
	}
	if !bytes.Equal(keccak(raw[:len(raw)-4])[:4], raw[len(raw)-4:]) {
		return errors.New("address checksum doesn't match")
	}
	switch prefix {
	case want[0]:
		if len(raw) != n+64+4 {
			return errors.New("address has the wrong length")
		}
		return nil
	case want[1]:
		return errors.New("use the wallet's primary address, not a subaddress")
	case want[2]:
		return errors.New("use the wallet's primary address, not an integrated address")
	}
	return fmt.Errorf("not a %s address", network)
}

// uvarint reads Monero's varint (the same LEB128 as encoding/binary).
func uvarint(b []byte) (uint64, int) {
	var v uint64
	for i, c := range b {
		if i == 10 {
			return 0, -1
		}
		v |= uint64(c&0x7f) << (7 * i)
		if c < 0x80 {
			return v, i + 1
		}
	}
	return 0, 0
}

// ReserveProofEntry is one output a reserve proof claims.
type ReserveProofEntry struct {
	TxID       string
	IndexInTx  uint64
	KeyImage   string
	SharedSecr string
}

const reserveProofHeader = "ReserveProofV2"

type reader struct {
	b   []byte
	err error
}

func (r *reader) bytes(n int) []byte {
	if r.err != nil {
		return nil
	}
	if len(r.b) < n {
		r.err = errors.New("reserve proof truncated")
		return nil
	}
	out := r.b[:n]
	r.b = r.b[n:]
	return out
}

func (r *reader) varint() uint64 {
	if r.err != nil {
		return 0
	}
	v, n := uvarint(r.b)
	if n <= 0 {
		r.err = errors.New("reserve proof: bad varint")
		return 0
	}
	r.b = r.b[n:]
	return v
}

// DecodeReserveProof reads a ReserveProofV2 string (wallet2::get_reserve_proof):
// base58 of a binary_archive with
//
//	vector<reserve_proof_entry>  varint count, then per entry: varint version (0),
//	                             txid[32], varint index_in_tx, shared_secret[32],
//	                             key_image[32], shared_secret_sig[64], key_image_sig[64]
//	unordered_map<pubkey, sig>   varint count, then per pair: varint 2, pubkey[32], sig[64]
//
// It returns the entries and rejects proofs that list an output or key image twice:
// wallet2::check_reserve_proof doesn't, so a crafted proof that repeats an output would
// count its amount twice.
func DecodeReserveProof(proof string) ([]ReserveProofEntry, error) {
	if !strings.HasPrefix(proof, reserveProofHeader) {
		return nil, errors.New("not a ReserveProofV2 string")
	}
	raw, err := Base58Decode(proof[len(reserveProofHeader):])
	if err != nil {
		return nil, fmt.Errorf("reserve proof: %w", err)
	}
	r := &reader{b: raw}
	count := r.varint()
	if r.err == nil && (count == 0 || count > 1000) {
		return nil, fmt.Errorf("reserve proof lists %d outputs", count)
	}
	entries := make([]ReserveProofEntry, 0, count)
	seenKI := map[string]bool{}
	seenOut := map[string]bool{}
	for i := uint64(0); i < count && r.err == nil; i++ {
		if v := r.varint(); r.err == nil && v != 0 {
			return nil, fmt.Errorf("reserve proof entry version %d", v)
		}
		txid := r.bytes(32)
		idx := r.varint()
		shared := r.bytes(32)
		ki := r.bytes(32)
		r.bytes(128) // two signatures
		if r.err != nil {
			break
		}
		e := ReserveProofEntry{TxID: hex.EncodeToString(txid), IndexInTx: idx, KeyImage: hex.EncodeToString(ki), SharedSecr: hex.EncodeToString(shared)}
		out := fmt.Sprintf("%s:%d", e.TxID, idx)
		if seenKI[e.KeyImage] || seenOut[out] {
			return nil, errors.New("reserve proof lists the same output twice")
		}
		seenKI[e.KeyImage], seenOut[out] = true, true
		entries = append(entries, e)
	}
	keys := r.varint()
	if r.err == nil && (keys == 0 || keys > 1000) {
		return nil, fmt.Errorf("reserve proof has %d spend keys", keys)
	}
	for i := uint64(0); i < keys && r.err == nil; i++ {
		if r.varint() != 2 && r.err == nil {
			return nil, errors.New("reserve proof: bad spend key pair")
		}
		r.bytes(96)
	}
	if r.err != nil {
		return nil, r.err
	}
	if len(r.b) != 0 {
		return nil, errors.New("reserve proof has trailing data")
	}
	return entries, nil
}
