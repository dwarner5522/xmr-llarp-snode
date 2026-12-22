package app

// The committed state on disk, so a restart replays only the blocks since the last save
// instead of the whole chain.
//
// The file is a header line (what the state belongs to, and its checksum) and the state's
// JSON, exactly the bytes the app hash is taken over. It's a shortcut, never the truth: a
// file that's missing, damaged or written by a version that encodes the state differently
// is ignored, and CometBFT replays from genesis as it would without one. On a restart
// CometBFT compares the app hash with its own blocks.

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"
)

const stateFormat = 1

type stateHeader struct {
	Format  int    `json:"format"`
	ChainID string `json:"chain_id"`
	Height  int64  `json:"height"`
	SHA256  string `json:"sha256"`
}

// PersistTo loads the state saved at path, if there's a usable one, and keeps saving it
// there: after a commit when the last save is older than every, and when Save is called.
// Call it before CometBFT connects.
func (a *App) PersistTo(path string, every time.Duration) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.statePath, a.saveEvery, a.lastSave = path, every, time.Now()
	st, chainID, err := loadState(path)
	switch {
	case errors.Is(err, os.ErrNotExist):
		a.logger.Info("no saved state yet: replaying the chain from its start")
	case err != nil:
		a.logger.Error("the saved state can't be used: replaying the chain from its start", "file", path, "err", err)
	default:
		a.committed, a.chainID, a.savedHeight = st, chainID, st.Height
		a.logger.Info("loaded the saved state", "height", st.Height)
	}
}

// Save writes the committed state now, unless it's saved already.
func (a *App) Save() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.save()
}

func (a *App) save() error {
	if a.statePath == "" || a.committed.Height == 0 || a.committed.Height == a.savedHeight {
		return nil
	}
	a.lastSave = time.Now() // a full disk is retried at the next interval, not every block
	if err := writeState(a.statePath, a.chainID, a.committed); err != nil {
		return err
	}
	a.savedHeight = a.committed.Height
	return nil
}

func writeState(path, chainID string, st *State) error {
	body, err := json.Marshal(st)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(body)
	head, err := json.Marshal(stateHeader{Format: stateFormat, ChainID: chainID, Height: st.Height, SHA256: hex.EncodeToString(sum[:])})
	if err != nil {
		return err
	}
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	// complete and on disk before it takes the old one's place: a power cut leaves one or the other
	tmp := path + ".tmp"
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	_, err = f.Write(append(append(head, '\n'), body...))
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Rename(tmp, path)
	}
	if err != nil {
		os.Remove(tmp)
		return err
	}
	if d, err := os.Open(dir); err == nil {
		d.Sync() // the rename itself; not every filesystem can, and an older file is fine too
		d.Close()
	}
	return nil
}

func loadState(path string) (*State, string, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, "", err
	}
	line, body, ok := bytes.Cut(raw, []byte("\n"))
	var h stateHeader
	if !ok || json.Unmarshal(line, &h) != nil {
		return nil, "", errors.New("not a state file")
	}
	if h.Format != stateFormat {
		return nil, "", fmt.Errorf("unknown format %d", h.Format)
	}
	if sum := sha256.Sum256(body); hex.EncodeToString(sum[:]) != h.SHA256 {
		return nil, "", errors.New("it's damaged (wrong checksum)")
	}
	st := NewState(Params{})
	if err := json.Unmarshal(body, st); err != nil {
		return nil, "", err
	}
	if h.ChainID == "" || st.Height <= 0 || st.Height != h.Height {
		return nil, "", errors.New("its header doesn't match its state")
	}
	// the app hash is taken over this encoding: another one would fork this node off
	if again, err := json.Marshal(st); err != nil || !bytes.Equal(again, body) {
		return nil, "", errors.New("this version encodes the state differently from the one that saved it")
	}
	return st, h.ChainID, nil
}
