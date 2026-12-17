package api

import (
	"context"
	"io"
	"strconv"
)

// captureAttempts is how many times a pcap is sent at most.
const captureAttempts = 3

// PutCapture sends the pcap of the capture session sessionID: PUT
// /terminals/<id>/pcap, the first length bytes of file as the raw body. Sent again, from the
// start of file, after a network error, a 429 or a 5xx (captureAttempts in all, at most the
// Attempts of the client, with its Backoff); any other answer (404, 409 already sent or too
// late, 413 too large) is final.
func (c *Client) PutCapture(ctx context.Context, sessionID int64, file io.ReaderAt, length int64) error {
	path := "/terminals/" + strconv.FormatInt(sessionID, 10) + "/pcap"
	var err error
	for attempt := 0; attempt < min(max(c.opts.Attempts, 1), captureAttempts); attempt++ {
		if attempt > 0 {
			if sleepErr := c.opts.Sleep(ctx, c.opts.Backoff.Delay(attempt-1)); sleepErr != nil {
				return err
			}
		}
		_, err = c.putRaw(ctx, path, io.NewSectionReader(file, 0, length), length, "application/vnd.tcpdump.pcap")
		if err == nil || !retryable(err) || ctx.Err() != nil {
			return err
		}
	}
	return err
}
