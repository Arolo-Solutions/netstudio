package api

import (
	"context"
	"math/rand/v2"
	"time"
)

// Backoff gives exponential delays with jitter: Base, then doubled at each attempt up to Max,
// each delay drawn between half and all of its value so that daemons do not retry in step.
type Backoff struct {
	Base time.Duration
	Max  time.Duration
}

// DefaultBackoff is used by the client and by the daemon loops: 1 s, 2 s, 4 s ... up to 60 s.
var DefaultBackoff = Backoff{Base: time.Second, Max: time.Minute}

// Delay returns the delay before retry number attempt (0 for the first retry).
func (b Backoff) Delay(attempt int) time.Duration {
	d := b.Base
	for i := 0; i < attempt && d < b.Max; i++ {
		d *= 2
	}
	if d > b.Max {
		d = b.Max
	}
	if d <= 0 {
		return 0
	}
	half := d / 2
	return half + rand.N(half+1)
}

// Sleep waits for d or until ctx ends; it returns ctx.Err() in the second case.
func Sleep(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}
