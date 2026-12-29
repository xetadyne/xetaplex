// SPDX-License-Identifier: MIT

// Package main implements the commit message formatter.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
)

// defaultLineWidth is the maximum allowed commit-message line length.
const defaultLineWidth = 80

// gitCommentPrefix is the default prefix Git uses for editor-buffer comments.
const gitCommentPrefix = "#"

// gitScissors follows the comment prefix at the end of the message in Git's verbose editor buffer.
const gitScissors = " ------------------------ >8 ------------------------"

// usageText describes the supported command-line interface.
const usageText = `usage: format_commit_message [--comment-prefix=PREFIX] [file]

Formats a commit message read from stdin or from file.

Input should contain an unwrapped Conventional Commits subject, followed by
blank-line-delimited body paragraphs. The formatter owns final line wrapping.
`

// trailerLinePattern matches common Git trailer lines.
var trailerLinePattern = regexp.MustCompile(`^[A-Za-z0-9-]+: .+$`)

// main formats a commit message and writes it to standard output.
func main() {
	// Run the command against the process streams.
	if err := run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

// run parses arguments, reads input, and writes the formatted message.
func run(
	args []string,
	stdin io.Reader,
	stdout io.Writer,
	stderr io.Writer,
) error {
	// Parse the optional file path argument.
	flags := flag.NewFlagSet("format_commit_message", flag.ContinueOnError)
	flags.SetOutput(stderr)
	prefix := flags.String("comment-prefix", gitCommentPrefix, "Git editor comment prefix")
	flags.Usage = func() {
		fmt.Fprint(stderr, usageText)
	}
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() > 1 {
		return errors.New("expected at most one input file")
	}

	// Read the unformatted commit message.
	input, err := readInput(flags.Args(), stdin)
	if err != nil {
		return err
	}

	// Format the message and write the result.
	formatted, err := formatCommitMessage(string(input), defaultLineWidth, *prefix)
	if err != nil {
		return err
	}
	if _, err := io.WriteString(stdout, formatted); err != nil {
		return fmt.Errorf("write formatted message: %w", err)
	}
	return nil
}

// readInput reads commit-message input from a file path or standard input.
func readInput(args []string, stdin io.Reader) ([]byte, error) {
	// Read from standard input when no path was provided.
	if len(args) == 0 {
		input, err := io.ReadAll(stdin)
		if err != nil {
			return nil, fmt.Errorf("read stdin: %w", err)
		}
		return input, nil
	}

	// Read from the single provided input file.
	input, err := os.ReadFile(args[0])
	if err != nil {
		return nil, fmt.Errorf("read %s: %w", args[0], err)
	}
	return input, nil
}

// formatCommitMessage formats an unwrapped commit message to width columns.
func formatCommitMessage(input string, width int, prefix string) (string, error) {
	// Reject an empty prefix before it can match every line.
	if prefix == "" {
		return "", errors.New("empty comment prefix")
	}

	// Validate the requested line width.
	if width <= 0 {
		return "", errors.New("line width must be positive")
	}

	// Normalize and remove Git editor comments before paragraph wrapping.
	normalized := normalizeLineEndings(input)
	message := stripGitCommentLines(normalized, prefix)

	// Split the cleaned message into blank-line-delimited paragraphs.
	paragraphs := splitParagraphs(message)
	if len(paragraphs) == 0 {
		return "", errors.New("commit message is empty")
	}

	// Validate and emit the Conventional Commits subject line.
	subject := collapseWhitespace(paragraphs[0])
	if subject == "" {
		return "", errors.New("commit subject is empty")
	}
	if visibleLength(subject) > width {
		return "", fmt.Errorf("commit subject exceeds %d characters", width)
	}
	lines := []string{subject}

	// Preserve a final Git trailer block rather than wrapping it as prose.
	bodyParagraphs := paragraphs[1:]
	var trailers []string
	if len(bodyParagraphs) != 0 && isTrailerBlock(bodyParagraphs[len(bodyParagraphs)-1]) {
		trailers = splitTrailerBlock(bodyParagraphs[len(bodyParagraphs)-1])
		bodyParagraphs = bodyParagraphs[:len(bodyParagraphs)-1]
	}

	// Wrap each body paragraph independently.
	for index, paragraph := range bodyParagraphs {
		text := collapseWhitespace(paragraph)
		if text == "" {
			continue
		}
		wrapped, err := wrapText(text, width)
		if err != nil {
			return "", fmt.Errorf("body paragraph %d: %w", index+1, err)
		}
		lines = append(lines, "")
		lines = append(lines, wrapped...)
	}

	// Append any Git trailers after the wrapped body paragraphs.
	if len(trailers) != 0 {
		lines = append(lines, "")
		lines = append(lines, trailers...)
	}

	// Terminate the message with exactly one final newline.
	return strings.Join(lines, "\n") + "\n", nil
}

// normalizeLineEndings converts platform line endings to newline bytes.
func normalizeLineEndings(input string) string {
	// Normalize CRLF and CR input so later line scanning has one delimiter.
	normalized := strings.ReplaceAll(input, "\r\n", "\n")
	normalized = strings.ReplaceAll(normalized, "\r", "\n")
	return normalized
}

// stripGitCommentLines removes Git comments and the verbose diff below them.
func stripGitCommentLines(input, prefix string) string {
	// Stop before the staged diff. Removing just the marker would make Git
	// include the diff in the final commit message.
	var lines []string
	for _, line := range strings.Split(input, "\n") {
		if line == prefix+gitScissors {
			break
		}

		// Keep issue references in prose.
		if strings.HasPrefix(line, prefix) {
			continue
		}
		lines = append(lines, line)
	}
	return strings.Join(lines, "\n")
}

// splitParagraphs returns non-empty paragraphs from commit-message input.
func splitParagraphs(input string) []string {
	// Collect non-empty lines into paragraphs separated by blank lines.
	var paragraphs []string
	var current []string
	for _, line := range strings.Split(input, "\n") {
		if strings.TrimSpace(line) == "" {
			if len(current) != 0 {
				paragraphs = append(paragraphs, strings.Join(current, "\n"))
				current = nil
			}
			continue
		}
		current = append(current, line)
	}
	if len(current) != 0 {
		paragraphs = append(paragraphs, strings.Join(current, "\n"))
	}

	return paragraphs
}

// isTrailerBlock reports whether paragraph contains only Git trailer lines.
func isTrailerBlock(paragraph string) bool {
	// Check every non-empty line in the paragraph.
	for _, line := range strings.Split(paragraph, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		if !trailerLinePattern.MatchString(line) {
			return false
		}
	}
	return true
}

// splitTrailerBlock returns normalized trailer lines from paragraph.
func splitTrailerBlock(paragraph string) []string {
	// Preserve trailer line boundaries while trimming surrounding whitespace.
	var trailers []string
	for _, line := range strings.Split(paragraph, "\n") {
		line = strings.TrimSpace(line)
		if line != "" {
			trailers = append(trailers, line)
		}
	}
	return trailers
}

// collapseWhitespace collapses all whitespace in text to single spaces.
func collapseWhitespace(text string) string {
	// Use strings.Fields so input newlines do not define wrapping.
	return strings.Join(strings.Fields(text), " ")
}

// wrapText wraps text to width columns without splitting words.
func wrapText(text string, width int) ([]string, error) {
	// Convert the paragraph into words and reject unwrappable words.
	words := strings.Fields(text)
	for _, word := range words {
		if visibleLength(word) > width {
			return nil, fmt.Errorf("word %q exceeds %d characters", word, width)
		}
	}

	// Build wrapped lines greedily at word boundaries.
	var lines []string
	var current string
	for _, word := range words {
		if current == "" {
			current = word
			continue
		}
		if visibleLength(current)+1+visibleLength(word) <= width {
			current += " " + word
			continue
		}
		lines = append(lines, current)
		current = word
	}
	if current != "" {
		lines = append(lines, current)
	}

	return lines, nil
}

// visibleLength returns the rune count used for commit-message wrapping.
func visibleLength(text string) int {
	// Count runes so non-ASCII prose is not measured as raw UTF-8 bytes.
	return len([]rune(text))
}
