package terminal

import (
	"regexp"
	"strings"
	"time"

	ssh_netos "github.com/Arolo-Solutions/ssh-client/netos"
)

// LoginWindow is how long the start of an SSH session is watched for the prompt.
const LoginWindow = 20 * time.Second

// loginTail is how much of the start of the session the watcher keeps.
const loginTail = 4096

// The password goes after "enable" only to the question that answers it at once: within
// EnableWindow, in the first enableOutput bytes after it, and only if the user typed nothing.
const (
	EnableWindow = 5 * time.Second
	enableOutput = 512
)

// escapes matches the terminal escape sequences a CLI wraps its prompt in (CSI, OSC, and the
// two-byte ones), as ssh-client strips them before matching a prompt.
var escapes = regexp.MustCompile(`\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.`)

// visible is text as a terminal shows it, escapes removed, the blanks at its end trimmed.
func visible(text string) string {
	return strings.TrimRight(escapes.ReplaceAllString(text, ""), " \t")
}

// lastLine is the last line of text.
func lastLine(text string) string {
	return strings.TrimSpace(text[strings.LastIndexAny(text, "\r\n")+1:])
}

// login watches the start of an SSH session with the ssh-client driver of the node kind: it
// answers the dialogs the driver knows (GetAutoResponses), says when the prompt shows
// (MatchPrompt), and, for an IOS-like CLI that signs the user in at ">", sends "enable" and
// the password once. The user sees all of it in the terminal; nothing is typed after the
// prompt, and nothing at all once LoginWindow is over.
type login struct {
	driver   ssh_netos.Netos
	key      string
	password string
	send     func(string)
	// ready is called once, with the prompt, when the CLI is ready.
	ready func(prompt string)
	// typedSince says whether the user typed after a time (nil: never).
	typedSince func(time.Time) bool

	until  time.Time
	buffer string
	enable bool // "enable" was sent
	// enableAt is when "enable" was sent, afterEnable the bytes seen since, answered whether
	// the password question had its one answer (or its chance).
	enableAt    time.Time
	afterEnable int
	answered    bool
	done        bool
}

func newLogin(kind, password string, send func(string), ready func(string)) *login {
	driver, key := Driver(kind)
	return &login{driver: driver, key: key, password: password, send: send, ready: ready, until: time.Now().Add(LoginWindow)}
}

// mayAnswerPassword says whether the password question that just came is the answer to
// "enable": the first one, soon after it, in its first bytes, the user having typed nothing.
func (l *login) mayAnswerPassword() bool {
	if l.answered || time.Since(l.enableAt) > EnableWindow || l.afterEnable > enableOutput {
		return false
	}
	return l.typedSince == nil || !l.typedSince(l.enableAt)
}

// feed looks at the next output of the session.
func (l *login) feed(data []byte) {
	if l.done {
		return
	}
	if time.Now().After(l.until) {
		l.done = true
		return
	}
	l.buffer += string(data)
	if len(l.buffer) > loginTail {
		l.buffer = l.buffer[len(l.buffer)-loginTail:]
	}
	for _, auto := range l.driver.GetAutoResponses() {
		if auto.Pattern.MatchString(l.buffer) {
			l.buffer = ""
			l.send(auto.Response)
			return
		}
	}
	if l.enable {
		l.afterEnable += len(data)
	}
	text := visible(l.buffer)
	if l.enable && !l.answered && strings.HasSuffix(strings.ToLower(text), "password:") {
		if l.mayAnswerPassword() {
			l.send(l.password + "\r")
		}
		// At most once: a later question is the user's (or the node's) business.
		l.answered = true
		l.buffer = ""
		return
	}
	if !l.matchPrompt(text) {
		return
	}
	prompt := lastLine(text)
	if !l.enable && enableKinds[l.key] && strings.HasSuffix(prompt, ">") {
		l.enable = true
		l.enableAt = time.Now()
		l.buffer = ""
		l.send("enable\r")
		return
	}
	l.done = true
	l.ready(prompt)
}

// spacedPrompt is a prompt with a blank before its "#" or "$", as FortiOS writes it
// ("FGT-VM # "), followed in a config section by the blocks it is in ("FGT-VM (api-user) # ",
// "FGT-VM (maestro-api) # "). ssh-client has no FortiOS driver and its generic one does not
// match it: the kinds without a driver try this one too (a candidate for an ssh-client driver).
var spacedPrompt = regexp.MustCompile(`(?:^|[\r\n])[\w\-.:/~()]+(?: \([^()\r\n]+\))* [#$] ?$`)

// matchPrompt says whether text ends with a prompt of the driver: on the whole visible end, or
// on its last line alone, for the patterns anchored at the start of a line.
func (l *login) matchPrompt(text string) bool {
	if l.driver.MatchPrompt(text) {
		return true
	}
	at := strings.LastIndexAny(text, "\r\n")
	if at >= 0 && l.driver.MatchPrompt(text[at+1:]) {
		return true
	}
	return l.key == "" && spacedPrompt.MatchString(text)
}
