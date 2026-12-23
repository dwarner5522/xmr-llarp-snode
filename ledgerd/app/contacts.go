package app

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"sync"
)

// Router contacts: how to reach the ledger's snodes over LLARP.
//
// The ledger lists snodes by key only. A relay that follows it (llarpd's ledger-whitelist)
// connects to nobody else, and its bootstraps needn't know any of them, so two snodes on
// the ledger could stay strangers, and a client of one could never find the other. So
// ledger nodes hand each other the signed contacts llarpd makes (self.signed).
//
// This is NOT ledger state: contacts are kept beside it, never hashed and never in a
// block, so nodes with and without this work together. A contact counts only if its snode
// signed it and is registered; the newest one wins.

const (
	maxContactSize = 2048 // llarpd's own limit is 1024
	maxContacts    = 512  // in one exchange
)

// Contact is a snode's signed router contact.
type Contact struct {
	Snode   string `json:"snode"`
	Updated uint64 `json:"updated"` // when the snode signed it, unix ms
	Raw     []byte `json:"contact"` // llarpd's bencoded RouterContact
}

// ContactBook holds the newest contact of each snode.
type ContactBook struct {
	mu sync.Mutex
	m  map[string]Contact
}

// ParseContact reads a router contact (version 0, what llarpd 0.11 writes) without
// checking its signature.
func ParseContact(raw []byte) (Contact, error) {
	if len(raw) > maxContactSize {
		return Contact{}, errors.New("router contact is too big")
	}
	var key []byte
	var updated uint64
	i := 1
	if len(raw) == 0 || raw[0] != 'd' {
		return Contact{}, errors.New("not a router contact")
	}
	for i < len(raw) && raw[i] != 'e' {
		k, next, err := bstring(raw, i)
		if err != nil {
			return Contact{}, err
		}
		end, err := bskip(raw, next, 0)
		if err != nil {
			return Contact{}, err
		}
		switch string(k) {
		case "k":
			if key, _, err = bstring(raw, next); err != nil {
				return Contact{}, err
			}
		case "u":
			if raw[next] != 'i' {
				return Contact{}, errors.New("router contact: bad time")
			}
			if updated, err = strconv.ParseUint(string(raw[next+1:end-1]), 10, 64); err != nil {
				return Contact{}, errors.New("router contact: bad time")
			}
		}
		i = end
	}
	if i != len(raw)-1 {
		return Contact{}, errors.New("not a router contact")
	}
	if len(key) != ed25519.PublicKeySize || updated == 0 {
		return Contact{}, errors.New("router contact has no key or time")
	}
	return Contact{Snode: hex.EncodeToString(key), Updated: updated, Raw: bytes.Clone(raw)}, nil
}

// Verify checks the snode's signature: over the whole contact with the signature, which
// is its last entry, zeroed.
func (c Contact) Verify() error {
	const tail = ed25519.SignatureSize + 1 // the signature and the closing 'e'
	mark := []byte("1:z64:")
	n := len(c.Raw)
	if n < tail+len(mark) || !bytes.Equal(c.Raw[n-tail-len(mark):n-tail], mark) {
		return errors.New("router contact isn't signed")
	}
	msg := bytes.Clone(c.Raw)
	sig := bytes.Clone(msg[n-tail : n-1])
	clear(msg[n-tail : n-1])
	pub, err := hex.DecodeString(c.Snode)
	if err != nil || len(pub) != ed25519.PublicKeySize || !ed25519.Verify(pub, msg, sig) {
		return errors.New("router contact has a bad signature")
	}
	return nil
}

func bstring(b []byte, i int) ([]byte, int, error) {
	if i < 0 || i >= len(b) {
		return nil, 0, errors.New("truncated bencode")
	}
	colon := bytes.IndexByte(b[i:], ':')
	if colon < 1 || colon > 5 {
		return nil, 0, errors.New("bad bencode string")
	}
	n, err := strconv.ParseUint(string(b[i:i+colon]), 10, 16)
	start := i + colon + 1
	if err != nil || start+int(n) > len(b) {
		return nil, 0, errors.New("bad bencode string")
	}
	return b[start : start+int(n)], start + int(n), nil
}

// bskip returns where the value at i ends.
func bskip(b []byte, i, depth int) (int, error) {
	if i >= len(b) || depth > 8 {
		return 0, errors.New("bad bencode")
	}
	switch b[i] {
	case 'i':
		end := bytes.IndexByte(b[i:], 'e')
		if end < 2 {
			return 0, errors.New("bad bencode integer")
		}
		return i + end + 1, nil
	case 'l', 'd': // a dict's keys and values are just an even list here
		i++
		for i < len(b) && b[i] != 'e' {
			var err error
			if i, err = bskip(b, i, depth+1); err != nil {
				return 0, err
			}
		}
		if i >= len(b) {
			return 0, errors.New("truncated bencode")
		}
		return i + 1, nil
	}
	_, end, err := bstring(b, i)
	return end, err
}

// AddContacts keeps the contacts that are news: signed by a registered snode and newer
// than what we have. It returns how many were kept, and why the last bad one wasn't.
func (a *App) AddContacts(raws [][]byte) (int, error) {
	if len(raws) > maxContacts {
		raws = raws[:maxContacts]
	}
	added, bad := 0, error(nil)
	for _, raw := range raws {
		c, err := ParseContact(raw)
		if err != nil {
			bad = err
			continue
		}
		if !a.registered(c.Snode) || !a.contacts.wants(c) { // before the costly check
			continue
		}
		if err := c.Verify(); err != nil {
			bad = fmt.Errorf("%s…: %w", c.Snode[:12], err)
			continue
		}
		if a.contacts.put(c) {
			added++
		}
	}
	return added, bad
}

// Contacts lists the contacts of registered snodes, sorted by key.
func (a *App) Contacts() []Contact {
	a.contacts.mu.Lock()
	all := make([]Contact, 0, len(a.contacts.m))
	for _, c := range a.contacts.m {
		all = append(all, c)
	}
	a.contacts.mu.Unlock()
	list := all[:0]
	for _, c := range all {
		if a.registered(c.Snode) {
			list = append(list, c)
		}
	}
	sort.Slice(list, func(i, j int) bool { return list[i].Snode < list[j].Snode })
	return list
}

func (a *App) registered(pk string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	_, ok := a.committed.Snodes[pk]
	return ok
}

func (b *ContactBook) wants(c Contact) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return c.Updated > b.m[c.Snode].Updated
}

func (b *ContactBook) put(c Contact) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if c.Updated <= b.m[c.Snode].Updated {
		return false
	}
	if b.m == nil {
		b.m = map[string]Contact{}
	}
	b.m[c.Snode] = c
	return true
}

// ContactsFile is the contacts as llarpd reads a list of them: a bencoded list.
func ContactsFile(list []Contact) []byte {
	var b bytes.Buffer
	b.WriteByte('l')
	for _, c := range list {
		b.Write(c.Raw)
	}
	b.WriteByte('e')
	return b.Bytes()
}

// queryContacts answers /contacts, and /contacts/exchange, whose data is the asker's own
// contacts (a JSON list of base64): both sides learn from one question, so a node nobody
// can call back still gets its contact out.
func (a *App) queryContacts(path string, data []byte) ([]byte, error) {
	if path == "/contacts/exchange" {
		var theirs []string
		if len(data) > maxContacts*maxContactSize*2 || json.Unmarshal(data, &theirs) != nil {
			return nil, errors.New("contacts must be a JSON list of base64 strings")
		}
		raws := make([][]byte, 0, len(theirs))
		for _, t := range theirs {
			if raw, err := base64.StdEncoding.DecodeString(t); err == nil {
				raws = append(raws, raw)
			}
		}
		a.AddContacts(raws)
	}
	return json.Marshal(a.Contacts())
}
