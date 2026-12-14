package main

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

type nativeResult struct {
	Usage map[string]any
	// Release only after finish has committed.
	Final       []byte
	ContentType string
}

func translateNative(plan nativePlan, src io.Reader, emit func([]byte) error) (nativeResult, error) {
	switch plan.RouteKind {
	case "responses":
		return translateResponses(plan, src, emit)
	case "messages":
		return translateMessages(plan, src, emit)
	case "chat":
		model := plan.EchoModel
		if model == "" {
			model = plan.Model
		}
		if plan.Stream {
			include, ok := plan.Plan["include_usage"].(bool)
			return streamNativeChat(model, !ok || include, src, emit)
		}
		return aggregateNativeChat(model, src)
	default:
		return nativeResult{}, errors.New("unsupported native route")
	}
}

func chatNumber(v any) float64     { n, _ := v.(float64); return n }
func chatString(v any) string      { s, _ := v.(string); return s }
func chatMap(v any) map[string]any { m, _ := v.(map[string]any); return m }
func chatList(v any) []any         { a, _ := v.([]any); return a }

// readChatSSE retains the highest cumulative usage even on read or write
// failure. Never include the upstream payload in diagnostics.
func readChatSSE(src io.Reader, consume func(map[string]any) error) (map[string]any, error) {
	const maxEvent = 8 << 20
	scanner := bufio.NewScanner(src)
	scanner.Buffer(make([]byte, 4096), maxEvent)
	var data []byte
	var usage map[string]any
	seen := false
	for scanner.Scan() {
		line := scanner.Bytes()
		if len(line) > 0 {
			field, value, _ := bytes.Cut(line, []byte(":"))
			value = bytes.TrimPrefix(value, []byte(" "))
			switch string(field) {
			case "event":
				if string(bytes.TrimSpace(value)) == "error" {
					return usage, errors.New("upstream SSE error")
				}
			case "data":
				if len(data)+len(value)+1 > maxEvent {
					return usage, errors.New("upstream SSE event too large")
				}
				data = append(data, value...)
				data = append(data, '\n')
			}
			continue
		}
		payload := bytes.TrimSpace(data)
		data = data[:0]
		if len(payload) == 0 {
			continue
		}
		if bytes.Equal(payload, []byte("[DONE]")) {
			if !seen {
				return usage, io.ErrUnexpectedEOF
			}
			return usage, nil
		}
		var chunk map[string]any
		if !utf8.Valid(payload) || json.Unmarshal(payload, &chunk) != nil || chunk == nil {
			return usage, errors.New("invalid upstream SSE data")
		}
		if u := chatMap(chunk["usage"]); len(u) > 0 && chatNumber(u["total_tokens"]) >= chatNumber(usage["total_tokens"]) {
			usage = u
		}
		if chunk["error"] != nil {
			return usage, errors.New("upstream SSE error")
		}
		switch chunk["code"] {
		case "11102", "11103", "11152", float64(11102), float64(11103), float64(11152):
			return usage, errors.New("upstream request rejected")
		}
		for _, v := range chatList(chunk["choices"]) {
			choice := chatMap(v)
			if choice == nil || choice["finish_reason"] == "error" {
				return usage, errors.New("invalid upstream choice or error finish")
			}
			if len(chatMap(choice["delta"])) > 0 || chatString(choice["finish_reason"]) != "" {
				seen = true
			}
		}
		if err := consume(chunk); err != nil {
			return usage, err
		}
	}
	if err := scanner.Err(); err != nil {
		return usage, err
	}
	return usage, io.ErrUnexpectedEOF
}

func newChatID(prefix string, size int) string {
	var b [16]byte
	rand.Read(b[:])
	return prefix + hex.EncodeToString(b[:size])
}

// Match normalize_usage_cache_aliases. A zero alias must not shadow a hit.
func normalizeChatUsage(u map[string]any) {
	prompt, input := chatMap(u["prompt_tokens_details"]), chatMap(u["input_tokens_details"])
	for _, v := range []any{prompt["cached_tokens"], u["prompt_cache_hit_tokens"], u["cache_read_input_tokens"], u["cached_tokens"], input["cached_tokens"], chatMap(u["completion_tokens_details"])["cached_tokens"]} {
		n := chatNumber(v)
		if raw, ok := v.(string); ok {
			parsed, err := strconv.ParseFloat(strings.TrimSpace(raw), 64)
			if err != nil {
				continue
			}
			n = parsed
		}
		n = math.Trunc(n)
		if !(n > 0) || math.IsInf(n, 1) {
			continue
		}
		if prompt == nil {
			prompt = map[string]any{}
			u["prompt_tokens_details"] = prompt
		}
		prompt["cached_tokens"] = n
		if input != nil {
			input["cached_tokens"] = n
		}
		u["prompt_cache_hit_tokens"], u["cache_read_input_tokens"], u["cached_tokens"] = n, n, n
		return
	}
}

// Count incrementally so a stream without usage does not require buffering text.
type chatTokenEstimate struct{ cjk, other int }

func (e *chatTokenEstimate) add(s string) {
	for _, r := range s {
		if r >= 0x4e00 && r <= 0x9fff || r >= 0x3400 && r <= 0x4dbf {
			e.cjk++
		} else {
			e.other++
		}
	}
}

func (e chatTokenEstimate) count() int {
	if e.cjk+e.other == 0 {
		return 0
	}
	return e.cjk + max(1, int(float64(e.other)/3.6))
}

func estimateChatUsage(u map[string]any, content, reasoning chatTokenEstimate) map[string]any {
	comp := content.count() + reasoning.count()
	if chatNumber(u["total_tokens"]) != 0 || comp == 0 {
		return u
	}
	prompt := max(1, comp/2)
	return map[string]any{"prompt_tokens": float64(prompt), "completion_tokens": float64(comp), "total_tokens": float64(prompt + comp),
		"completion_tokens_details": map[string]any{"reasoning_tokens": float64(reasoning.count())},
		"prompt_tokens_details":     map[string]any{"cached_tokens": float64(0)}}
}

func chatFrame(obj map[string]any) ([]byte, error) {
	var buf bytes.Buffer
	buf.WriteString("data: ")
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(obj); err != nil {
		return nil, err
	}
	buf.WriteByte('\n')
	return buf.Bytes(), nil
}

// Match clean_chunk without suppressing meaningful reasoning or tool fragments.
func cleanChatDelta(delta map[string]any) {
	if chatString(chatMap(delta["function_call"])["name"]) == "" {
		delete(delta, "function_call")
	}
	if len(chatList(delta["tool_calls"])) == 0 {
		delete(delta, "tool_calls")
	}
	for _, key := range []string{"extra_fields", "refusal", "reasoning_content"} {
		switch val := delta[key].(type) {
		case map[string]any:
			if len(val) == 0 {
				delete(delta, key)
			}
		case []any:
			if len(val) == 0 {
				delete(delta, key)
			}
		default:
			if val == nil || val == "" || val == false || val == float64(0) {
				delete(delta, key)
			}
		}
	}
}

func streamNativeChat(model string, include bool, src io.Reader, emit func([]byte) error) (nativeResult, error) {
	id := newChatID("chatcmpl-wb-", 8)
	makeChunk := func(delta map[string]any, finish any) map[string]any {
		return map[string]any{"id": id, "object": "chat.completion.chunk", "created": time.Now().Unix(), "model": model,
			"choices": []any{map[string]any{"index": 0, "delta": delta, "finish_reason": finish}}}
	}
	send := func(obj map[string]any) error {
		frame, err := chatFrame(obj)
		if err != nil {
			return err
		}
		return emit(frame)
	}
	var estimate chatTokenEstimate
	var finish string
	usage, err := readChatSSE(src, func(chunk map[string]any) error {
		delete(chunk, "usage")
		chunk["id"], chunk["model"] = id, model
		choices := chatList(chunk["choices"])
		keep := choices[:0]
		for _, v := range choices {
			choice := chatMap(v)
			delta := chatMap(choice["delta"])
			estimate.add(chatString(delta["reasoning_content"]))
			// Python releases text before the remaining role/reasoning delta.
			if text := chatString(delta["content"]); text != "" {
				estimate.add(text)
				delete(delta, "content")
				if err := send(makeChunk(map[string]any{"content": text}, nil)); err != nil {
					return err
				}
			}
			if reason := chatString(choice["finish_reason"]); reason != "" {
				finish = reason
			}
			if _, ok := choice["finish_reason"]; ok {
				choice["finish_reason"] = nil
			}
			cleanChatDelta(delta)
			if len(delta) > 0 {
				keep = append(keep, choice)
			}
		}
		if len(keep) == 0 {
			return nil
		}
		chunk["choices"] = keep
		return send(chunk)
	})
	result := nativeResult{Usage: usage, ContentType: "text/event-stream; charset=utf-8"}
	if err != nil {
		return result, err
	}
	normalizeChatUsage(usage)
	// As in Python, missing stream usage is estimated for settlement only.
	result.Usage = estimateChatUsage(usage, estimate, chatTokenEstimate{})
	var final []byte
	if finish != "" {
		final, err = chatFrame(makeChunk(map[string]any{}, finish))
		if err != nil {
			return result, err
		}
	}
	if include && usage != nil {
		chunk := makeChunk(map[string]any{}, nil)
		chunk["usage"] = usage
		frame, err := chatFrame(chunk)
		if err != nil {
			return result, err
		}
		final = append(final, frame...)
	}
	result.Final = append(final, "data: [DONE]\n\n"...)
	return result, nil
}

type chatTool struct {
	id, kind   string
	name, args strings.Builder
}
type chatTools map[int]*chatTool

func (tools chatTools) merge(index int, tc, fn map[string]any, legacy bool) {
	tool := tools[index]
	if tool == nil {
		tool = &chatTool{kind: chatString(tc["type"])}
		if tool.kind == "" {
			tool.kind = "function"
		}
		tools[index] = tool
	}
	if id := chatString(tc["id"]); id != "" {
		tool.id = id
	}
	if !legacy || tool.name.Len() == 0 {
		tool.name.WriteString(chatString(fn["name"]))
	}
	tool.args.WriteString(chatString(fn["arguments"]))
}

func (tools chatTools) ordered(finish string) []any {
	indices := make([]int, 0, len(tools))
	for i := range tools {
		indices = append(indices, i)
	}
	sort.Ints(indices)
	var calls []any
	for _, i := range indices {
		tool := tools[i]
		args := tool.args.String()
		if tool.name.Len() == 0 || (finish == "length" && strings.TrimSpace(args) != "" && !json.Valid([]byte(args))) {
			continue
		}
		if tool.id == "" {
			tool.id = newChatID("call_", 16)
		}
		calls = append(calls, map[string]any{"id": tool.id, "type": tool.kind, "function": map[string]any{"name": tool.name.String(), "arguments": args}})
	}
	return calls
}

func aggregateNativeChat(model string, src io.Reader) (nativeResult, error) {
	start := time.Now()
	var first float64
	var content, reasoning strings.Builder
	id, finish := "", "stop"
	tools := chatTools{}
	usage, err := readChatSSE(src, func(chunk map[string]any) error {
		if first == 0 {
			first = float64(time.Now().UnixNano()) / 1e9
		}
		if s := chatString(chunk["id"]); s != "" {
			id = s
		}
		for _, v := range chatList(chunk["choices"]) {
			choice := chatMap(v)
			delta := chatMap(choice["delta"])
			content.WriteString(chatString(delta["content"]))
			reasoning.WriteString(chatString(delta["reasoning_content"]))
			for _, raw := range chatList(delta["tool_calls"]) {
				tc := chatMap(raw)
				index := len(tools)
				if n, ok := tc["index"].(float64); ok {
					index = int(n)
				}
				tools.merge(index, tc, chatMap(tc["function"]), false)
			}
			if fc := chatMap(delta["function_call"]); chatString(fc["name"]) != "" {
				tools.merge(0, nil, fc, true)
			}
			if reason := chatString(choice["finish_reason"]); reason != "" {
				finish = reason
			}
		}
		return nil
	})
	result := nativeResult{Usage: usage, ContentType: "application/json; charset=utf-8"}
	if err != nil {
		return result, err
	}
	if id == "" {
		id = newChatID("chatcmpl-wb-", 8)
	}
	message := map[string]any{"role": "assistant", "content": content.String()}
	if reasoning.Len() > 0 {
		message["reasoning_content"] = reasoning.String()
	}
	if calls := tools.ordered(finish); len(calls) > 0 {
		message["tool_calls"] = calls
		if finish == "stop" {
			finish = "tool_calls"
		}
	} else if finish == "tool_calls" {
		finish = "stop"
	}
	if chatNumber(usage["total_tokens"]) == 0 {
		var c, r chatTokenEstimate
		c.add(content.String())
		r.add(reasoning.String())
		usage = estimateChatUsage(usage, c, r)
	}
	normalizeChatUsage(usage)
	result.Usage = usage
	body := map[string]any{"id": id, "model": model, "object": "chat.completion", "created": time.Now().Unix(),
		"choices":    []any{map[string]any{"index": 0, "message": message, "finish_reason": finish}},
		"elapsed_ms": time.Since(start).Milliseconds(), "first_chunk_at": first}
	if usage != nil {
		body["usage"] = usage
	}
	result.Final, err = json.Marshal(body)
	return result, err
}
