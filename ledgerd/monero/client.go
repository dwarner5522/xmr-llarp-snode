// Package monero is a small client for monerod and monero-wallet-rpc: JSON-RPC on
// /json_rpc plus plain JSON endpoints, with HTTP digest auth.
//
// Monero ties each digest nonce to the TCP connection that received it, so the client
// keeps one connection per server (MaxConnsPerHost 1, keep-alive) and answers the
// challenge on it.
package monero

import (
	"bytes"
	"crypto/md5"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
)

type Client struct {
	base     string
	user     string
	password string
	http     *http.Client

	mu        sync.Mutex // one request at a time: the challenge belongs to the connection
	challenge map[string]string
	nc        int
	id        int
}

// New takes a URL such as http://127.0.0.1:18081 and an optional "user:password".
func New(url, login string, timeout time.Duration) *Client {
	user, password, _ := strings.Cut(login, ":")
	return &Client{
		base:     strings.TrimRight(url, "/"),
		user:     user,
		password: password,
		http: &http.Client{
			Timeout: timeout,
			Transport: &http.Transport{
				MaxConnsPerHost: 1, MaxIdleConnsPerHost: 1, IdleConnTimeout: 60 * time.Second,
				// Monero nodes serve self-signed certificates and Monero accepts them by
				// default; this only matters for an https:// node
				TLSClientConfig: &tls.Config{InsecureSkipVerify: true}, //nolint:gosec
			},
		},
	}
}

var challengeRE = regexp.MustCompile(`(\w+)=(?:"([^"]*)"|([^\s,]+))`)

func parseChallenges(h http.Header) []map[string]string {
	var out []map[string]string
	for _, v := range h.Values("WWW-Authenticate") {
		scheme, rest, _ := strings.Cut(v, " ")
		if !strings.EqualFold(scheme, "digest") {
			continue
		}
		c := map[string]string{}
		for _, m := range challengeRE.FindAllStringSubmatch(rest, -1) {
			val := m[2]
			if val == "" {
				val = m[3]
			}
			c[strings.ToLower(m[1])] = val
		}
		if strings.EqualFold(c["algorithm"], "MD5") || c["algorithm"] == "" {
			out = append([]map[string]string{c}, out...) // plain MD5 first
		} else {
			out = append(out, c)
		}
	}
	return out
}

func md5hex(s string) string {
	h := md5.Sum([]byte(s))
	return hex.EncodeToString(h[:])
}

func (c *Client) authorization(path string) string {
	ch := c.challenge
	c.nc++
	nc := fmt.Sprintf("%08x", c.nc)
	b := make([]byte, 8)
	rand.Read(b)
	cnonce := hex.EncodeToString(b)
	alg := ch["algorithm"]
	if alg == "" {
		alg = "MD5"
	}
	ha1 := md5hex(c.user + ":" + ch["realm"] + ":" + c.password)
	if strings.EqualFold(alg, "MD5-sess") {
		ha1 = md5hex(ha1 + ":" + ch["nonce"] + ":" + cnonce)
	}
	ha2 := md5hex("POST:" + path)
	fields := []string{
		fmt.Sprintf(`username="%s"`, c.user), fmt.Sprintf(`realm="%s"`, ch["realm"]),
		fmt.Sprintf(`nonce="%s"`, ch["nonce"]), fmt.Sprintf(`uri="%s"`, path), "algorithm=" + alg,
	}
	if strings.Contains(ch["qop"], "auth") {
		resp := md5hex(ha1 + ":" + ch["nonce"] + ":" + nc + ":" + cnonce + ":auth:" + ha2)
		fields = append(fields, "qop=auth", "nc="+nc, fmt.Sprintf(`cnonce="%s"`, cnonce), fmt.Sprintf(`response="%s"`, resp))
	} else {
		fields = append(fields, fmt.Sprintf(`response="%s"`, md5hex(ha1+":"+ch["nonce"]+":"+ha2)))
	}
	if op, ok := ch["opaque"]; ok {
		fields = append(fields, fmt.Sprintf(`opaque="%s"`, op))
	}
	return "Digest " + strings.Join(fields, ", ")
}

// Post sends a JSON body to path and decodes the JSON reply into out.
func (c *Client) Post(path string, body, out any) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	data, err := json.Marshal(body)
	if err != nil {
		return err
	}
	refused := false
	for attempt := 0; attempt < 4; attempt++ {
		req, err := http.NewRequest("POST", c.base+path, bytes.NewReader(data))
		if err != nil {
			return err
		}
		req.Header.Set("Content-Type", "application/json")
		if c.user != "" && c.challenge != nil {
			req.Header.Set("Authorization", c.authorization(path))
		}
		resp, err := c.http.Do(req)
		if err != nil {
			return fmt.Errorf("can't reach %s: %w", c.base, err)
		}
		reply, err := io.ReadAll(io.LimitReader(resp.Body, 64<<20))
		resp.Body.Close()
		if err != nil {
			return fmt.Errorf("%s%s: %w", c.base, path, err)
		}
		if resp.StatusCode == http.StatusUnauthorized {
			ch := parseChallenges(resp.Header)
			if c.user == "" || len(ch) == 0 {
				return fmt.Errorf("%s: login required", c.base)
			}
			if c.challenge != nil && ch[0]["stale"] != "true" {
				if refused {
					return fmt.Errorf("%s: login refused", c.base)
				}
				refused = true
			}
			c.challenge, c.nc = ch[0], 0
			continue
		}
		if resp.StatusCode != http.StatusOK {
			return fmt.Errorf("%s%s: HTTP %d", c.base, path, resp.StatusCode)
		}
		if err := json.Unmarshal(reply, out); err != nil {
			return fmt.Errorf("%s%s: bad JSON reply: %w", c.base, path, err)
		}
		return nil
	}
	return fmt.Errorf("%s: login refused", c.base)
}

// Call is JSON-RPC 2.0 on /json_rpc.
func (c *Client) Call(method string, params, result any) error {
	c.mu.Lock()
	c.id++
	id := c.id
	c.mu.Unlock()
	var reply struct {
		Result json.RawMessage `json:"result"`
		Error  *struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := c.Post("/json_rpc", map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params}, &reply); err != nil {
		return err
	}
	if reply.Error != nil {
		return fmt.Errorf("%s: %s", method, reply.Error.Message)
	}
	if result == nil {
		return nil
	}
	if len(reply.Result) == 0 {
		return errors.New(method + ": empty result")
	}
	return json.Unmarshal(reply.Result, result)
}

// ---------------------------------------------------------------- monerod

type Daemon struct{ C *Client }

// Height is the number of blocks in the chain (the next block's height).
func (d Daemon) Height() (uint64, error) {
	var r struct {
		Count  uint64 `json:"count"`
		Status string `json:"status"`
	}
	if err := d.C.Call("get_block_count", map[string]any{}, &r); err != nil {
		return 0, err
	}
	return r.Count, nil
}

func (d Daemon) BlockHash(height uint64) (string, error) {
	var r struct {
		BlockHeader struct {
			Hash string `json:"hash"`
		} `json:"block_header"`
	}
	if err := d.C.Call("get_block_header_by_height", map[string]any{"height": height}, &r); err != nil {
		return "", err
	}
	return r.BlockHeader.Hash, nil
}

// BlockTxHashes lists the (non-coinbase) transactions in the block at height.
func (d Daemon) BlockTxHashes(height uint64) ([]string, error) {
	var r struct {
		TxHashes []string `json:"tx_hashes"`
	}
	if err := d.C.Call("get_block", map[string]any{"height": height}, &r); err != nil {
		return nil, err
	}
	return r.TxHashes, nil
}

type TxInfo struct {
	Hash        string
	Found       bool
	InPool      bool
	BlockHeight uint64
	KeyImages   []string // the inputs' key images
}

// Txs looks transactions up, decoding their inputs' key images.
func (d Daemon) Txs(hashes []string) (map[string]TxInfo, error) {
	var r struct {
		Status string   `json:"status"`
		Missed []string `json:"missed_tx"`
		Txs    []struct {
			TxHash      string `json:"tx_hash"`
			InPool      bool   `json:"in_pool"`
			BlockHeight uint64 `json:"block_height"`
			AsJSON      string `json:"as_json"`
		} `json:"txs"`
	}
	if err := d.C.Post("/get_transactions", map[string]any{"txs_hashes": hashes, "decode_as_json": true}, &r); err != nil {
		return nil, err
	}
	if r.Status != "OK" {
		return nil, fmt.Errorf("get_transactions: %s", r.Status)
	}
	out := map[string]TxInfo{}
	for _, h := range r.Missed {
		out[h] = TxInfo{Hash: h}
	}
	for _, t := range r.Txs {
		var body struct {
			Vin []struct {
				Key *struct {
					KImage string `json:"k_image"`
				} `json:"key"`
			} `json:"vin"`
		}
		if err := json.Unmarshal([]byte(t.AsJSON), &body); err != nil {
			return nil, fmt.Errorf("get_transactions: tx %s: %w", t.TxHash, err)
		}
		info := TxInfo{Hash: t.TxHash, Found: true, InPool: t.InPool, BlockHeight: t.BlockHeight}
		for _, in := range body.Vin {
			if in.Key != nil {
				info.KeyImages = append(info.KeyImages, in.Key.KImage)
			}
		}
		out[t.TxHash] = info
	}
	return out, nil
}

// ---------------------------------------------------------------- monero-wallet-rpc

// Wallet needs some wallet open (any one: checks don't use its keys).
type Wallet struct{ C *Client }

type ReserveCheck struct {
	Good  bool   `json:"good"`
	Total uint64 `json:"total"`
	Spent uint64 `json:"spent"`
}

func (w Wallet) CheckReserveProof(address, message, signature string) (ReserveCheck, error) {
	var r ReserveCheck
	err := w.C.Call("check_reserve_proof", map[string]any{"address": address, "message": message, "signature": signature}, &r)
	return r, err
}

type TxProofCheck struct {
	Good          bool   `json:"good"`
	Received      uint64 `json:"received"`
	InPool        bool   `json:"in_pool"`
	Confirmations uint64 `json:"confirmations"`
}

// CheckTxProof checks a `get_tx_proof` signature: what address received in txid.
func (w Wallet) CheckTxProof(txid, address, message, signature string) (TxProofCheck, error) {
	var r TxProofCheck
	err := w.C.Call("check_tx_proof", map[string]any{"txid": txid, "address": address, "message": message, "signature": signature}, &r)
	return r, err
}

// Verify checks a wallet message signature (the wallet's `sign`) made by address's
// spend key.
func (w Wallet) Verify(address, data, signature string) (bool, error) {
	var r struct {
		Good          bool   `json:"good"`
		SignatureType string `json:"signature_type"`
	}
	if err := w.C.Call("verify", map[string]any{"address": address, "data": data, "signature": signature}, &r); err != nil {
		return false, err
	}
	return r.Good && r.SignatureType == "spend", nil
}
