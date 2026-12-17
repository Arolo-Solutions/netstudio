package api

import (
	"errors"
	"fmt"
	"net/http"
)

// Error is an error answer of NetStudio: the HTTP status and the {code, message} body.
type Error struct {
	Status  int    `json:"-"`
	Code    string `json:"code"`
	Message string `json:"message"`
	// foreign: the body was not NetStudio's {code, message} (a proxy or maintenance page);
	// Code was then made from the status.
	foreign bool
}

func (e *Error) Error() string {
	return fmt.Sprintf("netstudio answered %d %s: %s", e.Status, e.Code, e.Message)
}

// Error codes of the daemon API (tests/contract/).
const (
	CodeUnauthorized = "unauthorized"
	CodeTokenInvalid = "token_invalid"
	CodeBadRequest   = "bad_request"
	CodeJobNotFound  = "job_not_found"
	CodeJobConflict  = "job_conflict"
)

// IsUnauthorized reports whether err is NetStudio refusing the credential: a 401 whose body
// is its {code: "unauthorized"} error. The daemon stops for good on it, so a 401
// from anything else on the way (a proxy, a maintenance page) does not count.
func IsUnauthorized(err error) bool {
	var apiErr *Error
	return errors.As(err, &apiErr) && apiErr.Status == http.StatusUnauthorized &&
		apiErr.Code == CodeUnauthorized && !apiErr.foreign
}

// StatusOf returns the HTTP status of an API error, or 0 when err is not one.
func StatusOf(err error) int {
	var apiErr *Error
	if errors.As(err, &apiErr) {
		return apiErr.Status
	}
	return 0
}

// IsRetryable reports whether a call that ended with err may succeed if sent again (see
// retryable): callers that retry on their own, as the archive download, use it.
func IsRetryable(err error) bool {
	return retryable(err)
}

// retryable reports whether a call that ended with err may succeed if sent again: network
// errors, 429, 5xx and a 401 that is not NetStudio refusing the credential. Other answers
// are final.
func retryable(err error) bool {
	var apiErr *Error
	if !errors.As(err, &apiErr) {
		return true
	}
	return apiErr.Status == http.StatusTooManyRequests || apiErr.Status >= 500 ||
		(apiErr.Status == http.StatusUnauthorized && !IsUnauthorized(err))
}
