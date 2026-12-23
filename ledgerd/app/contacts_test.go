package app

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"

	abcitypes "github.com/cometbft/cometbft/abci/types"
)

// contact makes a signed router contact the way llarpd does.
func contact(seed byte, updated uint64) (string, []byte) {
	priv := ed25519.NewKeyFromSeed(bytes.Repeat([]byte{seed}, 32))
	pub := priv.Public().(ed25519.PublicKey)
	head := fmt.Sprintf("d1:ald1:ci2e1:d3:iwp1:e32:%s1:i7:1.2.3.41:pi1090e1:vi0eee1:i7:opennet1:k32:%s1:p32:%s1:rli0ei0ei11ei1ee1:ui%de1:vi0e1:xle1:z64:",
		strings.Repeat("e", 32), pub, strings.Repeat("p", 32), updated)
	msg := append(append([]byte(head), make([]byte, 64)...), 'e')
	sig := ed25519.Sign(priv, msg)
	return fmt.Sprintf("%x", []byte(pub)), append(append([]byte(head), sig...), 'e')
}

func contactsApp(pks ...string) *App {
	a := New(nil, nil)
	for _, pk := range pks {
		a.committed.Snodes[pk] = &Snode{Pubkey: pk, Status: StatusActive}
	}
	return a
}

func TestContactFromLlarpd(t *testing.T) { // a real self.signed
	raw, err := os.ReadFile("testdata/self.signed")
	if err != nil {
		t.Fatal(err)
	}
	c, err := ParseContact(raw)
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Verify(); err != nil {
		t.Fatal(err)
	}
	for _, i := range []int{20, len(raw) - 10} { // any change breaks it
		bad := bytes.Clone(raw)
		bad[i] ^= 1
		if c, err := ParseContact(bad); err == nil && c.Verify() == nil {
			t.Fatalf("a contact changed at %d still verifies", i)
		}
	}
}

func TestContactJunk(t *testing.T) {
	_, raw := contact(1, 5)
	for i := range raw { // never panics, never accepted
		if c, err := ParseContact(raw[:i]); err == nil && c.Verify() == nil {
			t.Fatalf("accepted %d of %d bytes", i, len(raw))
		}
	}
	for _, s := range []string{"", "d", "de", "le", "d1:k", "d1:ui5", "d1:k99999:xe", "d1:uie1:k0:e", strings.Repeat("l", 3000), "d1:a" + strings.Repeat("l", 1000)} {
		if _, err := ParseContact([]byte(s)); err == nil {
			t.Fatalf("accepted %.20q", s)
		}
	}
}

func TestAddContacts(t *testing.T) {
	p1, old := contact(1, 100)
	_, newer := contact(1, 200)
	p2, forged := contact(2, 300)
	forged[len(forged)-5] ^= 1
	_, stranger := contact(3, 400)
	a := contactsApp(p1, p2)
	if n, err := a.AddContacts([][]byte{newer, old, forged, stranger, []byte("junk")}); n != 1 || err == nil {
		t.Fatalf("added %d, %v", n, err)
	}
	got := a.Contacts()
	if len(got) != 1 || got[0].Updated != 200 || !bytes.Equal(got[0].Raw, newer) {
		t.Fatalf("%+v", got)
	}
	if want := "l" + string(newer) + "e"; string(ContactsFile(got)) != want {
		t.Fatal("contacts file")
	}
	delete(a.committed.Snodes, p1) // it left the ledger
	if len(a.Contacts()) != 0 {
		t.Fatal("lists a snode that left")
	}
}

func TestContactsQuery(t *testing.T) {
	p1, c1 := contact(1, 100)
	p2, c2 := contact(2, 100)
	a := contactsApp(p1, p2)
	a.AddContacts([][]byte{c1})
	hash := a.committed.Hash()
	ask := func(path string, data []byte) (uint32, []Contact) {
		r, err := a.Query(context.Background(), &abcitypes.RequestQuery{Path: path, Data: data})
		if err != nil {
			t.Fatal(err)
		}
		var list []Contact
		json.Unmarshal(r.Value, &list)
		return r.Code, list
	}
	if code, l := ask("/contacts", nil); code != CodeOK || len(l) != 1 || l[0].Snode != p1 {
		t.Fatalf("%d %+v", code, l)
	}
	data, _ := json.Marshal([]string{base64.StdEncoding.EncodeToString(c2), "%%"})
	if code, l := ask("/contacts/exchange", data); code != CodeOK || len(l) != 2 {
		t.Fatalf("%d %+v", code, l)
	}
	if code, _ := ask("/contacts/exchange", []byte("{")); code == CodeOK {
		t.Fatal("took junk")
	}
	if !bytes.Equal(hash, a.committed.Hash()) {
		t.Fatal("contacts changed the ledger's state")
	}
}
