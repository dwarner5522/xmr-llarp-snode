package app

// Access leases (milestone G2, SNODE_WALLET_PLAN.md Section 5).
//
// A mining gateway signs leases with partially blind RSA (RSAPBSSA-SHA384-PSS-Randomized,
// draft-irtf-cfrg-partially-blind-rsa-02). The client chooses and blinds the message (a
// random 64-byte input: the scheme's 32-byte prefix and a 32-byte lease nonce), so the
// gateway never sees it; the public metadata, which the gateway does see, is the chain
// and the lease's expiry. One published key (the modulus) serves every expiry: each
// expiry gets its own exponent.
//
// This file verifies leases; xmrsnode/blindrsa.py signs and blinds. Both are checked
// against the draft's test vectors.

import (
	"bytes"
	"crypto/ed25519"
	"crypto/hkdf"
	"crypto/sha256"
	"crypto/sha512"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"fmt"
	"math/big"
	"net"
	"strconv"
)

const (
	LeaseMsgLen = 64 // PrepareRandomize's 32-byte prefix + the 32-byte lease nonce
	// LeaseSkew: clock difference tolerated between the gateway that issued a lease
	// and the snode checking it
	LeaseSkew = 15
	pssHLen   = 48 // SHA-384
	pssSLen   = 48
)

// Lease is what a client presents to a snode.
type Lease struct {
	Gateway string `json:"gateway"` // the issuing snode's pubkey
	Expiry  int64  `json:"expiry"`  // unix seconds
	Msg     string `json:"msg"`     // hex, LeaseMsgLen bytes
	Sig     string `json:"sig"`     // hex, the modulus length
}

// ID identifies a lease for double-use checks.
func (l Lease) ID() string {
	m, _ := hex.DecodeString(l.Msg)
	h := sha256.Sum256(m)
	return hex.EncodeToString(h[:])
}

// LeaseInfo is the public metadata a lease is signed under.
func LeaseInfo(chainID string, expiry int64) []byte {
	return []byte(fmt.Sprintf("xmr-llarp/v1/%s/lease/%d", chainID, expiry))
}

// LeasePeriod: leases are issued once per period (half a lease); one issued in period k
// expires at the end of period k+1.
func LeasePeriod(p Params) int64 { return p.LeaseSeconds / 2 }

// ParseLeaseKey reads a published lease key: the RSA modulus in hex, 2048 or 4096 bits.
func ParseLeaseKey(s string) (*big.Int, error) {
	b, err := hex.DecodeString(s)
	if err != nil || (len(b) != 256 && len(b) != 512) || b[0]&0x80 == 0 || b[len(b)-1]&1 == 0 || hex.EncodeToString(b) != s {
		return nil, errors.New("lease_key must be an odd 2048- or 4096-bit RSA modulus in lowercase hex")
	}
	return new(big.Int).SetBytes(b), nil
}

func validGossip(s string) error {
	host, port, err := net.SplitHostPort(s)
	if err != nil || host == "" || len(s) > 255 {
		return errors.New("gossip must be host:port")
	}
	if n, err := strconv.Atoi(port); err != nil || n < 1 || n > 65535 {
		return errors.New("gossip port must be 1..65535")
	}
	return nil
}

// VerifyLease checks a lease's form, its expiry against now, and its signature under the
// gateway's published key.
func VerifyLease(chainID string, p Params, key *big.Int, l Lease, now int64) error {
	period := LeasePeriod(p)
	switch {
	case l.Expiry%period != 0:
		return errors.New("the lease's expiry isn't on a period boundary")
	case l.Expiry <= now:
		return errors.New("the lease has expired")
	case l.Expiry > now+2*period+LeaseSkew:
		return errors.New("the lease's expiry is too far ahead")
	}
	msg, err := hex.DecodeString(l.Msg)
	if err != nil || len(msg) != LeaseMsgLen {
		return fmt.Errorf("the lease message must be %d bytes of hex", LeaseMsgLen)
	}
	sig, err := hex.DecodeString(l.Sig)
	if err != nil {
		return errors.New("the lease signature isn't hex")
	}
	if !PBRSAVerify(key, msg, LeaseInfo(chainID, l.Expiry), sig) {
		return errors.New("the lease signature doesn't verify")
	}
	return nil
}

// ---------------------------------------------------------------- RSAPBSSA-SHA384-PSS

func modLen(n *big.Int) int { return (n.BitLen() + 7) / 8 }

// DeriveExponent is the draft's DerivePublicKey: e' for this metadata.
func DeriveExponent(n *big.Int, info []byte) *big.Int {
	k := modLen(n)
	lam := k / 2
	ikm := append(append([]byte("key"), info...), 0)
	exp, err := hkdf.Key(sha512.New384, ikm, n.FillBytes(make([]byte, k)), "PBRSA", lam+16)
	if err != nil {
		panic(err) // only for absurd lengths
	}
	exp[0] &= 0x3F
	exp[lam-1] |= 0x01
	return new(big.Int).SetBytes(exp[:lam])
}

func msgPrime(info, msg []byte) []byte {
	b := append([]byte("msg"), byte(len(info)>>24), byte(len(info)>>16), byte(len(info)>>8), byte(len(info)))
	return append(append(b, info...), msg...)
}

func mgf1(seed []byte, n int) []byte {
	var out []byte
	for c := uint32(0); len(out) < n; c++ {
		h := sha512.New384()
		h.Write(seed)
		h.Write([]byte{byte(c >> 24), byte(c >> 16), byte(c >> 8), byte(c)})
		out = h.Sum(out)
	}
	return out[:n]
}

// PBRSAVerify: RSASSA-PSS-VERIFY (SHA-384, MGF1-SHA-384, 48-byte salt) of msg_prime
// under the exponent derived from info.
func PBRSAVerify(n *big.Int, msg, info, sig []byte) bool {
	k := modLen(n)
	if len(sig) != k {
		return false
	}
	s := new(big.Int).SetBytes(sig)
	if s.Cmp(n) >= 0 {
		return false
	}
	emBits := n.BitLen() - 1
	emLen := (emBits + 7) / 8
	m := new(big.Int).Exp(s, DeriveExponent(n, info), n)
	if m.BitLen() > emLen*8 {
		return false
	}
	em := m.FillBytes(make([]byte, emLen))
	if emLen < pssHLen+pssSLen+2 || em[emLen-1] != 0xbc {
		return false
	}
	masked, h := em[:emLen-pssHLen-1], em[emLen-pssHLen-1:emLen-1]
	top := byte(0xff >> (8*emLen - emBits))
	if masked[0]&^top != 0 {
		return false
	}
	db := mgf1(h, len(masked))
	for i := range db {
		db[i] ^= masked[i]
	}
	db[0] &= top
	pad := emLen - pssHLen - pssSLen - 2
	for _, b := range db[:pad] {
		if b != 0 {
			return false
		}
	}
	if db[pad] != 1 {
		return false
	}
	mHash := sha512.Sum384(msgPrime(info, msg))
	hh := sha512.New384()
	hh.Write(make([]byte, 8))
	hh.Write(mHash[:])
	hh.Write(db[len(db)-pssSLen:])
	return subtle.ConstantTimeCompare(hh.Sum(nil), h) == 1
}

// ---------------------------------------------------------------- double-use claims

// LeaseClaim: a snode announces that a client presented this lease to it. Snodes share
// claims by gossip; when two snodes claim the same lease, the earlier claim wins (then
// the lower entry pubkey) and the other snode refuses the lease from then on.
type LeaseClaim struct {
	ID     string `json:"id"`
	Entry  string `json:"entry"` // the claiming snode's pubkey
	Expiry int64  `json:"expiry"`
	Time   int64  `json:"time"` // unix milliseconds
	Sig    string `json:"sig"`  // the entry's snode key over ClaimMessage
}

func ClaimMessage(chainID string, c LeaseClaim) []byte {
	return []byte(fmt.Sprintf("xmr-llarp/v1/%s/lease-claim/%s/%d/%d", chainID, c.ID, c.Expiry, c.Time))
}

func SignClaim(chainID string, c *LeaseClaim, priv ed25519.PrivateKey) {
	c.Entry = hex.EncodeToString(priv.Public().(ed25519.PublicKey))
	c.Sig = hex.EncodeToString(ed25519.Sign(priv, ClaimMessage(chainID, *c)))
}

func VerifyClaim(chainID string, c LeaseClaim) error {
	pub, err := hex.DecodeString(c.Entry)
	if err != nil || len(pub) != ed25519.PublicKeySize {
		return errors.New("bad entry key")
	}
	sig, err := hex.DecodeString(c.Sig)
	if err != nil || len(sig) != ed25519.SignatureSize || !hex32RE.MatchString(c.ID) {
		return errors.New("bad claim encoding")
	}
	if !ed25519.Verify(pub, ClaimMessage(chainID, c), sig) {
		return errors.New("claim signature doesn't verify")
	}
	return nil
}

// Wins reports whether claim a takes precedence over b.
func (a LeaseClaim) Wins(b LeaseClaim) bool {
	if a.Time != b.Time {
		return a.Time < b.Time
	}
	return bytes.Compare([]byte(a.Entry), []byte(b.Entry)) < 0
}
