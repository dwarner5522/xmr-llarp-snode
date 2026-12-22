package app

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	abcitypes "github.com/cometbft/cometbft/abci/types"
	cmtlog "github.com/cometbft/cometbft/libs/log"
)

func info(t *testing.T, a *App) *abcitypes.ResponseInfo {
	t.Helper()
	r, err := a.Info(context.Background(), &abcitypes.RequestInfo{})
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func restarted(path string, m Monero) *App {
	a := New(cmtlog.NewNopLogger(), m)
	a.PersistTo(path, time.Hour)
	return a
}

// A restarted ledger goes on from its saved state and gets the same app hashes as one
// that never stopped, through registrations, epochs and payees.
func TestRestartFromSavedState(t *testing.T) {
	path := filepath.Join(t.TempDir(), "data", "state")
	h := newHarness(t, nil, newSnode(), newSnode())
	h.app.PersistTo(path, 0) // no file yet; save every block
	if r := info(t, h.app); r.LastBlockHeight != 0 {
		t.Fatalf("before the first block: height %d", r.LastBlockHeight)
	}
	sn := newSnode()
	h.register(sn, h.address("op"), 50*X)
	for i := 0; i < 7; i++ {
		h.block()
	}

	b := restarted(path, h.m)
	if r := info(t, b); r.LastBlockHeight != h.h || !bytes.Equal(r.LastBlockAppHash, h.app.committed.Hash()) {
		t.Fatalf("restarted at %d, want %d with the same app hash", r.LastBlockHeight, h.h)
	}
	if b.ChainID() != testChain {
		t.Fatalf("chain id %q", b.ChainID())
	}
	other := *h
	other.app = b
	sn2 := newSnode()
	proof, _ := h.m.stake(sn2.pk, h.address("op2"), 50*X)
	reg := h.registerTx(sn2, h.address("op2"), 50*X, 0, nil, proof)
	for i := 0; i < 12; i++ {
		var txs [][]byte
		if i == 3 {
			txs = [][]byte{reg}
		}
		r1, r2 := h.block(txs...), other.block(txs...)
		if i == 3 && (r1[0].Code != r2[0].Code || r1[0].Log != r2[0].Log) {
			t.Fatalf("results differ: %v / %v", r1[0], r2[0])
		}
		if !bytes.Equal(h.app.committed.Hash(), b.committed.Hash()) {
			t.Fatalf("app hashes differ at height %d", h.h)
		}
	}
}

// Saves are spaced out; Save (shutdown) writes what's newer than the last one.
func TestSaveInterval(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state")
	h := newHarness(t, nil)
	h.app.PersistTo(path, time.Hour)
	h.block()
	if _, err := os.Stat(path); err == nil {
		t.Fatal("saved before the interval passed")
	}
	h.app.lastSave = time.Now().Add(-2 * time.Hour)
	h.block()
	h.block()
	if got := info(t, restarted(path, nil)).LastBlockHeight; got != 2 {
		t.Fatalf("saved height %d, want 2", got)
	}
	if err := h.app.Save(); err != nil {
		t.Fatal(err)
	}
	if got := info(t, restarted(path, nil)).LastBlockHeight; got != 3 {
		t.Fatalf("saved height %d after Save, want 3", got)
	}
}

// Anything wrong with the file means a replay from genesis, never a wrong state.
func TestUnusableSavedState(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state")
	h := newHarness(t, nil)
	h.app.PersistTo(path, 0)
	h.block()
	good, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	line, body, _ := bytes.Cut(good, []byte("\n"))
	flipped := bytes.Clone(good)
	flipped[len(flipped)-5] ^= 1
	// right checksum, but a field this version doesn't know
	var st State
	json.Unmarshal(body, &st)
	newer := filepath.Join(t.TempDir(), "newer")
	writeRaw(t, newer, append(append([]byte{}, body[:len(body)-1]...), []byte(`,"new_field":1}`)...), st.Height)
	newerRaw, _ := os.ReadFile(newer)
	for name, raw := range map[string][]byte{
		"empty": {}, "header only": line, "cut short": good[:len(good)/2], "flipped bit": flipped,
		"other format":  bytes.Replace(good, []byte(`"format":1`), []byte(`"format":2`), 1),
		"wrong height":  bytes.Replace(good, []byte(`"height":1`), []byte(`"height":9`), 1),
		"newer version": newerRaw, "garbage": []byte("hello\nworld"),
	} {
		if err := os.WriteFile(path, raw, 0o600); err != nil {
			t.Fatal(err)
		}
		if r := info(t, restarted(path, nil)); r.LastBlockHeight != 0 || len(r.LastBlockAppHash) != 0 {
			t.Errorf("%s: used anyway, height %d", name, r.LastBlockHeight)
		}
	}
	// a leftover half-written temp file doesn't matter
	os.WriteFile(path, good, 0o600)
	os.WriteFile(path+".tmp", good[:10], 0o600)
	if r := info(t, restarted(path, nil)); r.LastBlockHeight != 1 {
		t.Fatal("the good file wasn't used")
	}
}

// A state that can't be written doesn't stop the ledger.
func TestUnwritableState(t *testing.T) {
	dir := t.TempDir()
	os.WriteFile(filepath.Join(dir, "file"), nil, 0o600)
	h := newHarness(t, nil)
	h.app.PersistTo(filepath.Join(dir, "file", "state"), 0)
	h.block()
	h.block()
	if h.app.Save() == nil {
		t.Fatal("Save didn't report the failure")
	}
}

func writeRaw(t *testing.T, path string, body []byte, height int64) {
	t.Helper()
	sum := sha256.Sum256(body)
	head, _ := json.Marshal(stateHeader{Format: stateFormat, ChainID: testChain, Height: height, SHA256: hex.EncodeToString(sum[:])})
	if err := os.WriteFile(path, append(append(head, '\n'), body...), 0o600); err != nil {
		t.Fatal(err)
	}
}
