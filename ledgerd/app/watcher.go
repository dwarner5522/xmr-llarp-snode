package app

import (
	"context"
	"sync"
	"time"
)

// SpendWatcher follows the Monero chain and notices when a staked output is spent
// (milestone M4). It reads every transaction's inputs in each new block and keeps the
// (key image, txid) pairs that spend staked outputs. The block proposer turns them into
// stake_spent transactions in PrepareProposal; every validator still checks them
// against its own Monero node (verifyExternal), so a watcher can't invent a spend.
//
// It starts from the Monero anchor recorded with each stake, so spends that happened
// before the watcher started (or before this node joined) are still found.
type SpendWatcher struct {
	m      Monero
	staked func() map[string]uint64 // key image -> Monero height to scan from

	mu    sync.Mutex
	next  uint64            // next block to scan
	known map[string]bool   // key images already being watched
	found map[string]string // key image -> spending txid
}

func NewSpendWatcher(m Monero, staked func() map[string]uint64) *SpendWatcher {
	return &SpendWatcher{m: m, staked: staked, known: map[string]bool{}, found: map[string]string{}}
}

// Found returns the spends seen so far for outputs that are still staked.
func (w *SpendWatcher) Found(stillStaked func(ki string) bool) []StakeSpentBody {
	w.mu.Lock()
	defer w.mu.Unlock()
	var out []StakeSpentBody
	for ki, txid := range w.found {
		if stillStaked(ki) {
			out = append(out, StakeSpentBody{KeyImage: ki, TxID: txid})
		} else {
			delete(w.found, ki) // handled
		}
	}
	return out
}

// Run scans until ctx ends, every interval.
func (w *SpendWatcher) Run(ctx context.Context, interval time.Duration, logf func(string, ...any)) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		if err := w.scan(); err != nil && logf != nil {
			logf("spend watcher: %v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

const (
	scanBatch      = 500  // blocks per round, so a long catch-up doesn't stall
	noAnchorWindow = 1000 // blocks looked back for stakes made before any anchor
)

func (w *SpendWatcher) scan() error {
	staked := w.staked()
	if len(staked) == 0 {
		return nil
	}
	tip, err := w.m.Height()
	if err != nil {
		return err
	}
	w.mu.Lock()
	// new stakes: rescan from their anchor if that's behind where we are
	for ki, from := range staked {
		// staked before the ledger's first Monero anchor: there's no recorded height, so
		// look back a fixed window instead of scanning from Monero's genesis
		if from == 0 && tip > noAnchorWindow {
			from = tip - noAnchorWindow
		}
		if !w.known[ki] {
			w.known[ki] = true
			if w.next == 0 || from < w.next {
				w.next = from
			}
		}
	}
	for ki := range w.known {
		if _, ok := staked[ki]; !ok {
			delete(w.known, ki)
		}
	}
	from := w.next
	w.mu.Unlock()

	to := tip // the chain's height: blocks 0..tip-1 exist
	if to > from+scanBatch {
		to = from + scanBatch
	}
	for h := from; h < to; h++ {
		hashes, err := w.m.BlockTxHashes(h)
		if err != nil {
			return err
		}
		if len(hashes) > 0 {
			txs, err := w.m.Txs(hashes)
			if err != nil {
				return err
			}
			w.mu.Lock()
			for txid, t := range txs {
				for _, ki := range t.KeyImages {
					if _, ok := staked[ki]; ok {
						w.found[ki] = txid
					}
				}
			}
			w.mu.Unlock()
		}
		w.mu.Lock()
		w.next = h + 1
		w.mu.Unlock()
	}
	return nil
}
