package jobs

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"io"
	"os/exec"
	"strings"
	"syscall"
	"time"
)

// maxCommandLine is the most bytes of one output line RunCommand gives; the rest of a longer
// line is dropped and lineCut ends it.
const maxCommandLine = 64 << 10

const lineCut = " [line cut]"

// lookPath is exec.LookPath (a variable for the tests).
var lookPath = exec.LookPath

// RunCommand runs name with args in dir and calls line for each line of its stdout and
// stderr (a carriage return also ends a line, as docker build prints progress). The command
// runs in its own process group, killed as a whole when ctx ends (make starts docker build,
// which starts more).
func RunCommand(ctx context.Context, dir string, env []string, name string, args []string, line func(string)) error {
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Dir = dir
	cmd.Env = env
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		if cmd.Process == nil {
			return nil
		}
		return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}
	cmd.WaitDelay = 10 * time.Second
	reader, writer := io.Pipe()
	cmd.Stdout = writer
	cmd.Stderr = writer
	done := make(chan struct{})
	go func() {
		defer close(done)
		scanner := bufio.NewScanner(reader)
		scanner.Buffer(make([]byte, 64*1024), 2*maxCommandLine)
		scanner.Split(cutLines())
		for scanner.Scan() {
			if text := strings.TrimRight(scanner.Text(), " \t"); text != "" {
				line(text)
			}
		}
		_, _ = io.Copy(io.Discard, reader)
	}()
	err := cmd.Start()
	if err == nil {
		err = cmd.Wait()
	}
	writer.Close()
	<-done
	if errors.Is(err, exec.ErrWaitDelay) {
		return nil
	}
	return err
}

// cutLines splits on \n and \r, and cuts a line longer than maxCommandLine instead of failing
// the scan (a scanner stops for good at a token over its buffer, and the rest of the output
// with it): its start ends with lineCut, the rest up to the end of the line is dropped.
func cutLines() bufio.SplitFunc {
	skipping := false
	return func(data []byte, atEOF bool) (int, []byte, error) {
		end := bytes.IndexAny(data, "\n\r")
		switch {
		case skipping && end >= 0:
			skipping = false
			return end + 1, nil, nil
		case skipping:
			return len(data), nil, nil
		case end > maxCommandLine:
			return end + 1, cutLine(data), nil
		case end >= 0:
			return end + 1, data[:end], nil
		case len(data) >= maxCommandLine:
			skipping = true
			return len(data), cutLine(data), nil
		case atEOF && len(data) > 0:
			return len(data), data, nil
		}
		return 0, nil, nil
	}
}

// cutLine returns the first maxCommandLine bytes of a line, then lineCut.
func cutLine(line []byte) []byte {
	return append(bytes.Clone(line[:maxCommandLine]), lineCut...)
}
