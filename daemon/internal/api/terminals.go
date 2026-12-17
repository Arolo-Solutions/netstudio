package api

import (
	"context"
	"net/http"
	"time"
)

// Web terminal relay. A terminal.session job starts a
// session on the daemon; its keystrokes and its output then go through two calls that carry
// every session of the host at once, so that the host holds one long-poll whatever the
// number of terminals: POST /terminals/poll (input, size, close) and POST /terminals/output.

// TerminalMaxWait is the longest wait of POST /terminals/poll NetStudio accepts, in seconds.
const TerminalMaxWait = 20

// TerminalPollRequest is the body of POST /terminals/poll: what the daemon has of each
// session it runs. NetStudio answers at once when one of them has news, else after Wait.
type TerminalPollRequest struct {
	Wait     int                `json:"wait"`
	Sessions []TerminalPollItem `json:"sessions"`
}

// TerminalPollItem is one session the daemon runs: the last input chunk it wrote to the node
// (InputSeq, 0 before the first) and the size of its terminal.
type TerminalPollItem struct {
	ID       int64 `json:"id"`
	InputSeq int64 `json:"input_seq"`
	Cols     int   `json:"cols"`
	Rows     int   `json:"rows"`
}

// TerminalPollResponse lists the sessions with news. Unlisted holds the live sessions of the
// host the daemon did not list (a session claimed while the poll was on its way): the daemon
// polls again once it runs them. Busy says NetStudio answered without waiting, for want of a
// thread (its long waits are capped): the daemon polls again a second later.
type TerminalPollResponse struct {
	Sessions []TerminalNews `json:"sessions"`
	Unlisted []int64        `json:"unlisted,omitempty"`
	Busy     bool           `json:"busy,omitempty"`
}

// TerminalNews is what changed for one session: input chunks after InputSeq, in order, the
// size the browser asks for, and Close when the session must end (Reason says why).
type TerminalNews struct {
	ID     int64           `json:"id"`
	Input  []TerminalChunk `json:"input"`
	Cols   int             `json:"cols"`
	Rows   int             `json:"rows"`
	Close  bool            `json:"close"`
	Reason string          `json:"reason,omitempty"`
}

// TerminalChunk is a numbered piece of a stream; Data is base64 in JSON ([]byte).
type TerminalChunk struct {
	Seq  int64  `json:"seq"`
	Data []byte `json:"data"`
}

// TerminalOutputRequest is the body of POST /terminals/output.
type TerminalOutputRequest struct {
	Sessions []TerminalOutput `json:"sessions"`
}

// TerminalOutput is the output of one session since the last call: Data numbered Seq (from
// 1, one number per call that carries data, so that a call sent again is stored once), and
// State when it changed ("open" once the shell runs, with the host key the node presented
// and, for SSH, whether it differs from the key of the previous session of the container).
type TerminalOutput struct {
	ID             int64  `json:"id"`
	Seq            int64  `json:"seq,omitempty"`
	Data           []byte `json:"data,omitempty"`
	State          string `json:"state,omitempty"`
	HostKey        string `json:"host_key,omitempty"`
	HostKeyChanged bool   `json:"host_key_changed,omitempty"`
}

// TerminalOutputResponse acknowledges each session: Seq is the last chunk NetStudio stored,
// Close says the session must end.
type TerminalOutputResponse struct {
	Sessions []TerminalAck `json:"sessions"`
}

// TerminalAck is the answer for one session of TerminalOutputRequest.
type TerminalAck struct {
	ID     int64  `json:"id"`
	Seq    int64  `json:"seq"`
	Close  bool   `json:"close"`
	Reason string `json:"reason,omitempty"`
}

// TerminalPoll long-polls for the input of the terminal sessions of the host (POST
// /terminals/poll). Not retried here: the caller polls again, with backoff after an error.
func (c *Client) TerminalPoll(ctx context.Context, req TerminalPollRequest) (TerminalPollResponse, error) {
	var out TerminalPollResponse
	err := c.call(ctx, call{
		method: http.MethodPost, path: "/terminals/poll", body: req, out: &out,
		timeout: callTimeout + time.Duration(max(req.Wait, 0))*time.Second,
	})
	return out, err
}

// TerminalOutput posts the output and state of the terminal sessions (POST
// /terminals/output). Not retried here: the caller sends the same chunks again.
func (c *Client) TerminalOutput(ctx context.Context, req TerminalOutputRequest) (TerminalOutputResponse, error) {
	var out TerminalOutputResponse
	err := c.call(ctx, call{method: http.MethodPost, path: "/terminals/output", body: req, out: &out})
	return out, err
}
