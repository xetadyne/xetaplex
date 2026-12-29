// SPDX-License-Identifier: MIT

// Package main tests the commit message formatter.
package main

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestFormatCommitMessageWrapsBodyParagraphs verifies body paragraph wrapping.
func TestFormatCommitMessageWrapsBodyParagraphs(t *testing.T) {
	// Format a message whose body is intentionally unwrapped.
	input := strings.Join([]string{
		"docs: add commit formatter",
		"",
		"Document the deterministic commit-message formatting tool " +
			"so authors can write natural unwrapped body paragraphs and " +
			"let the tool enforce line length.",
	}, "\n")
	formatted, err := formatCommitMessage(input, defaultLineWidth, gitCommentPrefix)
	if err != nil {
		t.Fatalf("format commit message: %v", err)
	}

	// Verify that paragraph separation and line lengths are correct.
	assertLinesAtMost(t, formatted, defaultLineWidth)
	if !strings.Contains(formatted, "\n\nDocument the deterministic") {
		t.Fatalf(
			"formatted message did not preserve subject/body break:\n%s",
			formatted,
		)
	}
}

// TestFormatCommitMessageCollapsesParagraphNewlines verifies wrapping ownership.
func TestFormatCommitMessageCollapsesParagraphNewlines(t *testing.T) {
	// Format a body paragraph that contains internal newlines.
	input := strings.Join([]string{
		"docs: normalize message wrapping",
		"",
		"Use the formatter",
		"to own wrapping",
		"rather than hand-wrapping text.",
	}, "\n")
	formatted, err := formatCommitMessage(input, defaultLineWidth, gitCommentPrefix)
	if err != nil {
		t.Fatalf("format commit message: %v", err)
	}

	// Verify that internal newlines were treated as spaces.
	expected := strings.Join([]string{
		"docs: normalize message wrapping",
		"",
		"Use the formatter to own wrapping rather than hand-wrapping text.",
		"",
	}, "\n")
	if formatted != expected {
		t.Fatalf("unexpected formatted message:\n%s", formatted)
	}
}

// TestFormatCommitMessageRejectsLongSubject verifies subject-line validation.
func TestFormatCommitMessageRejectsLongSubject(t *testing.T) {
	// Format a message with a subject that cannot be legally wrapped.
	input := strings.Repeat("x", defaultLineWidth+1)
	if _, err := formatCommitMessage(input, defaultLineWidth, gitCommentPrefix); err == nil {
		t.Fatal("expected long subject error")
	}
}

// TestFormatCommitMessagePreservesTrailers verifies Git trailer preservation.
func TestFormatCommitMessagePreservesTrailers(t *testing.T) {
	// Format a commit message that ends with a trailer block.
	input := strings.Join([]string{
		"docs: preserve commit trailers",
		"",
		"Explain that Git trailers should remain line-oriented rather than " +
			"being treated as prose paragraphs.",
		"",
		"Signed-off-by: Example Author <author@example.invalid>",
		"Co-authored-by: Test User <test@example.invalid>",
	}, "\n")
	formatted, err := formatCommitMessage(input, defaultLineWidth, gitCommentPrefix)
	if err != nil {
		t.Fatalf("format commit message: %v", err)
	}

	// Verify that each trailer remains on its own line.
	if !strings.Contains(
		formatted,
		"\n\nSigned-off-by: Example Author <author@example.invalid>\n"+
			"Co-authored-by: Test User <test@example.invalid>\n",
	) {
		t.Fatalf("formatted message did not preserve trailers:\n%s", formatted)
	}
}

// TestFormatCommitMessageStripsGitComments verifies editor-comment cleanup.
func TestFormatCommitMessageStripsGitComments(t *testing.T) {
	// Format an amend-buffer-style message that includes Git comment lines.
	input := strings.Join([]string{
		"docs: align example comments with guidelines",
		"",
		"Apply the repository documentation-comment standard across the " +
			"Go formatter and its tests.",
		"",
		"Signed-off-by: Example Author <author@example.invalid>",
		"",
		"# Please enter the commit message for your changes. Lines starting",
		"# with '#' will be ignored, and an empty message aborts the commit.",
		"#",
		"# Date: Fri Jun 5 20:57:27 2026 -0600",
		"#",
		"# On branch main",
	}, "\n")
	formatted, err := formatCommitMessage(input, defaultLineWidth, gitCommentPrefix)
	if err != nil {
		t.Fatalf("format commit message: %v", err)
	}

	// Verify that comment text is absent and the trailer remains preserved.
	assertLinesAtMost(t, formatted, defaultLineWidth)
	if strings.Contains(formatted, "will be ignored") {
		t.Fatalf("formatted message retained Git comments:\n%s", formatted)
	}
	if !strings.Contains(
		formatted,
		"\n\nSigned-off-by: Example Author <author@example.invalid>\n",
	) {
		t.Fatalf("formatted message did not preserve trailer:\n%s", formatted)
	}
}

// TestVerboseCommit excludes the diff Git adds to a verbose editor buffer.
func TestVerboseCommit(t *testing.T) {
	// Use a real scissors line and an overlong diff line. Only message prose
	// should be subject to the line-length check.
	message := "docs: explain the example\n\nSee issue #23.\n"
	input := message + "\n# Changes to be committed:\n" +
		"# ------------------------ >8 ------------------------\n" +
		"diff --git a/file b/file\n+" + strings.Repeat("x", 100) + "\n"
	got, err := formatCommitMessage(input, defaultLineWidth, gitCommentPrefix)
	if err != nil || got != message {
		t.Fatalf("verbose commit produced %q, %v", got, err)
	}
}

// TestCommentPrefix keeps a leading issue number with a custom Git prefix.
func TestCommentPrefix(t *testing.T) {
	// Drive the command with the same argument as the hook.
	message := "docs: explain the example\n\n#23 is relevant.\n"
	input := message + "\n// Changes to be committed:\n" +
		"// ------------------------ >8 ------------------------\n" +
		"diff --git a/file b/file\n"
	var output bytes.Buffer
	err := run([]string{"--comment-prefix=//"}, strings.NewReader(input), &output, &output)
	if err != nil || output.String() != message {
		t.Fatalf("custom prefix produced %q, %v", output.String(), err)
	}
}

// TestRunReadsFromFile verifies the file-path input mode.
func TestRunReadsFromFile(t *testing.T) {
	// Write an unwrapped commit message to a temporary input file.
	dir := t.TempDir()
	path := filepath.Join(dir, "message.txt")
	input := "docs: read from file\n\nFormat this paragraph from a file.\n"
	if err := os.WriteFile(path, []byte(input), 0o600); err != nil {
		t.Fatalf("write temp message: %v", err)
	}

	// Run the command against the file and capture stdout.
	var stdout bytes.Buffer
	var stderr bytes.Buffer
	if err := run([]string{path}, nil, &stdout, &stderr); err != nil {
		t.Fatalf("run formatter: %v\nstderr:\n%s", err, stderr.String())
	}

	// Verify that the command emitted a formatted message.
	if !strings.Contains(stdout.String(), "docs: read from file\n\n") {
		t.Fatalf("unexpected stdout:\n%s", stdout.String())
	}
}

// assertLinesAtMost fails the test when any line exceeds width runes.
func assertLinesAtMost(t *testing.T, text string, width int) {
	t.Helper()

	// Check each output line independently.
	for index, line := range strings.Split(strings.TrimRight(text, "\n"), "\n") {
		if visibleLength(line) > width {
			t.Fatalf("line %d is too long: %q", index+1, line)
		}
	}
}
