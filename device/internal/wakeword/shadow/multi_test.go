package shadow

import (
	"errors"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/wilbowes/EchoMuse/internal/wakeword"
)

// fakeHead is an extra classifier whose score the test sets.
type fakeHead struct {
	mu    sync.Mutex
	score float32
	fail  bool
	calls int
	// window is a copy of the last feature window it was handed.
	window []float32
}

func (h *fakeHead) Classify(feats []float32) (float32, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.calls++
	h.window = append(h.window[:0], feats...)
	if h.fail {
		return 0, errors.New("synthetic head failure")
	}
	return h.score, nil
}

func (h *fakeHead) set(score float32) {
	h.mu.Lock()
	h.score = score
	h.mu.Unlock()
}

type closeCount struct{ n int }

func (c *closeCount) Close() error { c.n++; return nil }

func collect() (func(Crossing), func() []Crossing) {
	var mu sync.Mutex
	var got []Crossing
	return func(c Crossing) {
			mu.Lock()
			got = append(got, c)
			mu.Unlock()
		}, func() []Crossing {
			mu.Lock()
			defer mu.Unlock()
			return append([]Crossing(nil), got...)
		}
}

// A personal phrase crossing its own bar is reported with its model, and the
// primary's two-frame barge rule does not apply to it.
func TestAnExtraCrossesOnItsOwnBarAndSaysWhichItIs(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	head := &fakeHead{score: 0.1}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
		{Model: "hey_princess_mermaid", Threshold: 0.65, Personal: true, Cls: head}}, cb)
	defer s.Close()
	pushAll(t, s, 20)

	head.set(0.7)
	pushAll(t, s, 1)
	waitFor(t, "the extra's crossing", func() bool { return len(got()) == 1 })
	c := got()[0]
	if c.Model != "hey_princess_mermaid" || c.Primary || !c.Personal ||
		c.Threshold != 0.65 || c.Score != 0.7 {
		t.Fatalf("crossing = %+v", c)
	}
}

func TestThePrimaryCrossingSaysItIsThePrimary(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	head := &fakeHead{score: 0.1}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
		{Model: "hey_wing_nut", Threshold: 0.65, Personal: true, Cls: head}}, cb)
	defer s.Close()
	pushAll(t, s, 20)
	inf.set(0.9, 0)
	pushAll(t, s, 1)
	waitFor(t, "the primary's crossing", func() bool { return len(got()) == 1 })
	if c := got()[0]; c.Model != "hey_leo" || !c.Primary || c.Personal {
		t.Fatalf("crossing = %+v", c)
	}
}

// Two classifiers on one frame: the winner is the higher score RELATIVE TO
// ITS OWN BAR, never the higher raw score.
func TestTwoOnOneFrameTheHigherRatioWins(t *testing.T) {
	cases := []struct {
		name           string
		primary, extra float32
		wantModel      string
		wantPrimary    bool
	}{
		// 0.66/0.5 = 1.32 beats 0.80/0.65 = 1.23, though 0.80 > 0.66.
		{"primary by ratio", 0.66, 0.80, "hey_leo", true},
		// 0.55/0.5 = 1.10 loses to 0.80/0.65 = 1.23.
		{"extra by ratio", 0.55, 0.80, "hey_grok", false},
		// An exact tie keeps the primary.
		{"tie keeps primary", 0.5, 0.65, "hey_leo", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			inf := &fakeInferer{score: 0.1}
			head := &fakeHead{score: 0.1}
			cb, got := collect()
			s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
				{Model: "hey_grok", Threshold: 0.65, Personal: true, Cls: head}}, cb)
			defer s.Close()
			pushAll(t, s, 20)
			inf.set(tc.primary, 0)
			head.set(tc.extra)
			pushAll(t, s, 1)
			waitFor(t, "one crossing", func() bool { return len(got()) == 1 })
			// Refractory: the rest of the utterance raises nothing more.
			pushAll(t, s, 4)
			if n := len(got()); n != 1 {
				t.Fatalf("%d crossings for one frame window, want 1", n)
			}
			c := got()[0]
			if c.Model != tc.wantModel || c.Primary != tc.wantPrimary {
				t.Fatalf("winner %+v, want %s", c, tc.wantModel)
			}
			st := s.Drain()
			if st.Crossings != 1 {
				t.Fatalf("stats count %d crossings, want 1", st.Crossings)
			}
			won := 0
			for _, cs := range st.Classifiers {
				won += int(cs.Crossings)
			}
			if won != 1 {
				t.Fatalf("per-classifier wins sum to %d, want 1", won)
			}
		})
	}
}

func TestPickWinnerPrefersRatioAndKeepsOrderOnTie(t *testing.T) {
	if _, ok := pickWinner(nil); ok {
		t.Fatal("no candidates, no winner")
	}
	w, _ := pickWinner([]candidate{
		{idx: 0, score: 0.9, threshold: 0.9},
		{idx: 1, score: 0.7, threshold: 0.5},
		{idx: 2, score: 0.99, threshold: 0.95},
	})
	if w.idx != 1 {
		t.Fatalf("winner %d, want 1 (ratio 1.4)", w.idx)
	}
	w, _ = pickWinner([]candidate{{idx: 2, score: 0.6, threshold: 0.6}, {idx: 3, score: 0.5, threshold: 0.5}})
	if w.idx != 2 {
		t.Fatalf("tie went to %d", w.idx)
	}
}

// Over playback an extra follows the primary's rule (HV-389): the barge bar,
// two consecutive frames, dated from the first.
func TestAnExtraUsesTheBargeBarOverPlayback(t *testing.T) {
	inf := &fakeInferer{score: 0.01}
	head := &fakeHead{score: 0.01}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
		{Model: "hey_grok", Threshold: 0.65, Personal: true, Cls: head}}, cb)
	defer s.Close()
	s.SetBargeThreshold(0.25, func() bool { return true })
	pushAll(t, s, 20)

	// Isolated frames, one of them over its own bar too: the reply's own
	// voice does this, and one frame must not cut it.
	for _, v := range []float32{0.3, 0.01, 0.9, 0.01} {
		head.set(v)
		pushAll(t, s, 1)
	}
	if n := len(got()); n != 0 {
		t.Fatalf("an extra crossed on isolated frames: %+v", got())
	}

	head.set(0.3) // over the barge bar, well below its own
	first := time.Now().Add(-500 * time.Millisecond)
	b := make([]byte, wakeword.ChunkSamples*2)
	s.PushBytesAt(b, first)
	s.PushBytesAt(b, first.Add(80*time.Millisecond))
	waitFor(t, "the extra at the barge bar", func() bool { return len(got()) == 1 })
	if c := got()[0]; c.Model != "hey_grok" || c.Threshold != 0.25 || !c.Personal || !c.At.Equal(first) {
		t.Fatalf("crossing %+v, want hey_grok at 0.25 dated from the first frame", c)
	}
}

// Quiet, an extra keeps its own bar on one frame, and the barge bar never
// raises a bar already below it.
func TestTheBargeBarOnlyLowersAnExtrasBar(t *testing.T) {
	for _, tc := range []struct {
		name    string
		playing bool
		barge   float32
		score   float32
		want    int
	}{
		{"quiet, below its own bar", false, 0.25, 0.4, 0},
		{"quiet, over its own bar", false, 0.25, 0.7, 1},
		{"playing, barge bar above its own", true, 0.9, 0.7, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			head := &fakeHead{score: 0.01}
			cb, got := collect()
			s := NewMultiScorer(&fakeInferer{score: 0.01}, 0.95, "hey_leo", []Extra{
				{Model: "x", Threshold: 0.65, Cls: head}}, cb)
			defer s.Close()
			s.SetBargeThreshold(tc.barge, func() bool { return tc.playing })
			pushAll(t, s, 20)
			head.set(tc.score)
			pushAll(t, s, 1)
			head.set(0.01)
			pushAll(t, s, 2)
			if n := len(got()); n != tc.want {
				t.Fatalf("%d crossings, want %d", n, tc.want)
			}
		})
	}
}

// The two frames must come from the SAME head, and must not span a failed
// frame or a Reset.
func TestTheTwoFrameRuleIsPerHead(t *testing.T) {
	a, b := &fakeHead{score: 0.01}, &fakeHead{score: 0.01}
	cb, got := collect()
	s := NewMultiScorer(&fakeInferer{score: 0.01}, 0.5, "hey_leo", []Extra{
		{Model: "a", Threshold: 0.65, Cls: a}, {Model: "b", Threshold: 0.65, Cls: b}}, cb)
	defer s.Close()
	s.SetBargeThreshold(0.25, func() bool { return true })
	pushAll(t, s, 20)
	a.set(0.3)
	pushAll(t, s, 1)
	a.set(0.01)
	b.set(0.3)
	pushAll(t, s, 1)
	b.mu.Lock()
	b.fail = true
	b.mu.Unlock()
	pushAll(t, s, 1)
	b.mu.Lock()
	b.fail = false
	b.mu.Unlock()
	pushAll(t, s, 1)
	s.Reset()
	pushAll(t, s, 16)
	if n := len(got()); n != 0 {
		t.Fatalf("crossed without two consecutive frames of one head: %+v", got())
	}
	pushAll(t, s, 1)
	waitFor(t, "b's second frame", func() bool { return len(got()) == 1 })
	if c := got()[0]; c.Model != "b" {
		t.Fatalf("crossing %+v", c)
	}
}

// A word one frame ahead at the barge bar must not take the crossing, and with
// it the refractory, from a stronger one still on its first frame, whichever of
// them is the primary and however low that first frame scored. The hold is one
// frame at most, and a word alone is not held at all.
func TestAWeakWordNeverSwallowsAStrongerBarge(t *testing.T) {
	type step struct{ leo, grok, mermaid float32 }
	const q = 0.01
	for _, tc := range []struct {
		name  string
		steps []step
		model string
		score float32
		// firesOn is the step that raises the crossing, datedFrom the step
		// whose capture time it carries.
		firesOn, datedFrom int
	}{
		{"primary confirms and wins", []step{{q, .27, q}, {.95, .27, q}, {.95, q, q}}, "hey_leo", .95, 2, 1},
		{"primary confirms, extra still up", []step{{q, .27, q}, {.95, .27, q}, {.95, .27, q}}, "hey_leo", .95, 2, 1},
		{"primary does not confirm", []step{{q, .27, q}, {.95, .27, q}, {q, q, q}}, "hey_grok", .27, 2, 0},
		{"primary rises from below the extra", []step{{q, .27, q}, {.26, .27, q}, {.95, .27, q}}, "hey_leo", .95, 2, 1},
		{"primary rises past a higher extra", []step{{q, .35, q}, {.30, .35, q}, {.95, .35, q}}, "hey_leo", .95, 2, 1},
		{"strong extra, weak rising primary", []step{{q, .95, q}, {.26, .95, q}, {.28, .95, q}}, "hey_grok", .95, 2, 0},
		{"weak extra, rising extra", []step{{q, .27, q}, {q, .27, .26}, {q, .27, .95}}, "mermaid", .95, 2, 1},
		{"weak extra, rising earlier extra", []step{{q, q, .27}, {q, .26, .27}, {q, .95, .27}}, "hey_grok", .95, 2, 1},
		{"weak primary, rising extra", []step{{.27, q, q}, {.27, .26, q}, {.27, .95, q}}, "hey_grok", .95, 2, 1},
		{"held primary wins a tie", []step{{.27, q, q}, {.27, .27, q}, {q, .27, q}}, "hey_leo", .27, 2, 0},
		{"confirming primary wins a tie", []step{{q, .27, q}, {.27, .27, q}, {.27, .27, q}}, "hey_leo", .27, 2, 1},
		{"held word still rising", []step{{.26, q, q}, {.30, .26, q}, {.95, .50, q}}, "hey_leo", .95, 2, 0},
		// Both confirmed on step 1; the one behind there overtakes, and is
		// still dated from its own first frame.
		{"runner-up overtakes during the hold", []step{{.26, .30, q}, {.28, .32, .26}, {.95, .32, q}}, "hey_leo", .95, 2, 0},
		{"solo extra", []step{{q, .27, q}, {q, .27, q}, {q, .27, q}}, "hey_grok", .27, 1, 0},
		{"solo primary", []step{{.27, q, q}, {.27, q, q}, {.27, q, q}}, "hey_leo", .27, 1, 0},
		{"both confirm on one frame", []step{{.95, .27, q}, {.95, .27, q}, {.95, .27, q}}, "hey_leo", .95, 1, 0},
		// A third word starting on the deciding frame does not extend the hold.
		{"no chain, newcomer fades", []step{{q, .27, q}, {.26, .27, q}, {q, .27, .95}, {q, .27, .95}}, "hey_grok", .27, 2, 0},
		{"no chain, newcomer confirms", []step{{q, .27, q}, {.26, .27, q}, {.40, .27, .95}, {.40, .27, .95}}, "hey_leo", .40, 2, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			inf := &fakeInferer{score: q}
			grok, mermaid := &fakeHead{score: q}, &fakeHead{score: q}
			cb, got := collect()
			s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
				{Model: "hey_grok", Threshold: 0.65, Personal: true, Cls: grok},
				{Model: "mermaid", Threshold: 0.65, Personal: true, Cls: mermaid}}, cb)
			defer s.Close()
			s.SetBargeThreshold(0.25, func() bool { return true })
			pushAll(t, s, 20)

			start := time.Now().Add(-500 * time.Millisecond)
			at := func(i int) time.Time { return start.Add(time.Duration(i) * 80 * time.Millisecond) }
			push := func(i int, st step) {
				inf.set(st.leo, 0)
				grok.set(st.grok)
				mermaid.set(st.mermaid)
				before := s.processed()
				s.PushBytesAt(make([]byte, wakeword.ChunkSamples*2), at(i))
				waitFor(t, "a frame to be scored", func() bool { return s.processed() > before })
			}
			for i, st := range tc.steps {
				push(i, st)
				// The scorer decides under the lock that counted the frame, so
				// this is exact, where the callback may still be in flight.
				want := uint64(0)
				if i >= tc.firesOn {
					want = 1
				}
				if n := s.peek().Crossings; n != want {
					t.Fatalf("%d crossings after step %d, want %d", n, i, want)
				}
			}
			// One utterance is one wake, and nothing is left held.
			push(len(tc.steps), step{q, q, q})
			push(len(tc.steps)+1, step{q, q, q})
			if n := len(got()); n != 1 {
				t.Fatalf("%d crossings, want 1: %+v", n, got())
			}
			if c := got()[0]; c.Model != tc.model || c.Score != tc.score || !c.At.Equal(at(tc.datedFrom)) {
				t.Fatalf("crossing %+v, want %s at %v dated from frame %d", c, tc.model, tc.score, tc.datedFrom)
			}
		})
	}
}

// A frame that fails to score drops what was held for it.
func TestAScorerErrorDropsAHeldCrossing(t *testing.T) {
	inf := &fakeInferer{score: 0.01}
	head := &fakeHead{score: 0.01}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
		{Model: "hey_grok", Threshold: 0.65, Cls: head}}, cb)
	defer s.Close()
	s.SetBargeThreshold(0.25, func() bool { return true })
	pushAll(t, s, 20)
	head.set(0.27)
	pushAll(t, s, 1)
	inf.set(0.95, 0)
	pushAll(t, s, 1)
	fail := func(v bool) { inf.mu.Lock(); inf.failEmbed = v; inf.mu.Unlock() }
	fail(true)
	pushAll(t, s, 1)
	if st := s.peek(); st.Errors != 1 {
		t.Fatalf("%d errors, want 1", st.Errors)
	}
	fail(false)
	inf.set(0.01, 0)
	head.set(0.01)
	pushAll(t, s, 20)
	if n := len(got()); n != 0 {
		t.Fatalf("a stale crossing survived the error: %+v", got())
	}
}

// A Reset between the two frames drops a crossing that was held.
func TestAResetDropsAHeldCrossing(t *testing.T) {
	inf := &fakeInferer{score: 0.01}
	head := &fakeHead{score: 0.01}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
		{Model: "hey_grok", Threshold: 0.65, Cls: head}}, cb)
	defer s.Close()
	s.SetBargeThreshold(0.25, func() bool { return true })
	pushAll(t, s, 20)
	head.set(0.27)
	pushAll(t, s, 1)
	inf.set(0.95, 0)
	pushAll(t, s, 1)
	s.Reset()
	inf.set(0.01, 0)
	head.set(0.01)
	pushAll(t, s, 20)
	if n := len(got()); n != 0 {
		t.Fatalf("a stale crossing survived the reset: %+v", got())
	}
}

// Every head sees the SAME embedding window the primary scored.
func TestExtrasReadThePrimarysWindow(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	a, b := &fakeHead{}, &fakeHead{}
	s := NewMultiScorer(inf, 0.5, "p", []Extra{
		{Model: "a", Threshold: 0.6, Cls: a}, {Model: "b", Threshold: 0.6, Cls: b}}, nil)
	defer s.Close()
	pushAll(t, s, 20)
	a.mu.Lock()
	b.mu.Lock()
	defer a.mu.Unlock()
	defer b.mu.Unlock()
	if a.calls == 0 || a.calls != b.calls {
		t.Fatalf("calls a=%d b=%d", a.calls, b.calls)
	}
	if len(a.window) != wakeword.FeatWindow*wakeword.FeatDim {
		t.Fatalf("window of %d values", len(a.window))
	}
}

// A failing extra is counted against itself and never costs the primary a
// frame or a wake.
func TestAFailingExtraNeverCostsThePrimary(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	bad := &fakeHead{fail: true}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{{Model: "broken", Threshold: 0.5, Cls: bad}}, cb)
	defer s.Close()
	pushAll(t, s, 20)
	inf.set(0.9, 0)
	pushAll(t, s, 1)
	waitFor(t, "the primary's crossing", func() bool { return len(got()) == 1 })
	st := s.Drain()
	if st.Classifiers[1].Errors == 0 || !strings.Contains(st.LastErr, "broken") {
		t.Fatalf("extra errors not counted: %+v", st)
	}
	if st.Classifiers[0].Frames != st.Classifiers[1].Frames || st.Classifiers[0].Frames == 0 {
		t.Fatalf("frames primary %d extra %d", st.Classifiers[0].Frames, st.Classifiers[1].Frames)
	}
}

// The refractory is shared: once any head fires, none fires again for the
// rest of the utterance.
func TestOneUtteranceIsOneWakeWhicheverHeadHeardIt(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	head := &fakeHead{score: 0.1}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{{Model: "x", Threshold: 0.6, Cls: head}}, cb)
	defer s.Close()
	pushAll(t, s, 20)
	head.set(0.9)
	pushAll(t, s, 1)
	waitFor(t, "the first crossing", func() bool { return len(got()) == 1 })
	inf.set(0.9, 0) // the primary follows inside the refractory
	pushAll(t, s, 5)
	if n := len(got()); n != 1 {
		t.Fatalf("%d crossings, want 1", n)
	}
}

// Per-classifier timing reaches the stats, primary first.
func TestStatsCarryEachClassifiersCost(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	s := NewMultiScorer(inf, 0.5, "hey_leo", []Extra{
		{Model: "hey_princess_mermaid", Threshold: 0.65, Personal: true, Cls: &fakeHead{}},
		{Model: "hey_grok", Threshold: 0.7, Personal: true, Cls: &fakeHead{}}}, nil)
	defer s.Close()
	pushAll(t, s, 20)
	st := s.Drain()
	if len(st.Classifiers) != 3 {
		t.Fatalf("%d classifier entries, want 3", len(st.Classifiers))
	}
	want := []struct {
		model             string
		primary, personal bool
		thr               float32
	}{{"hey_leo", true, false, 0.5}, {"hey_princess_mermaid", false, true, 0.65}, {"hey_grok", false, true, 0.7}}
	for i, w := range want {
		c := st.Classifiers[i]
		if c.Model != w.model || c.Primary != w.primary || c.Personal != w.personal || c.Threshold != w.thr {
			t.Fatalf("entry %d = %+v", i, c)
		}
		if c.Frames == 0 {
			t.Fatalf("entry %d scored no frames", i)
		}
	}
	// Drained: a second window starts from zero.
	if st2 := s.Drain(); st2.Classifiers[1].Frames != 0 || st2.FeatureUsMax != 0 {
		t.Fatalf("not reset: %+v", st2)
	}
}

func TestExtraThresholdsChangeLive(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	head := &fakeHead{score: 0.6}
	cb, got := collect()
	s := NewMultiScorer(inf, 0.5, "p", []Extra{{Model: "x", Threshold: 0.9, Cls: head}}, cb)
	defer s.Close()
	pushAll(t, s, 20)
	if len(got()) != 0 {
		t.Fatal("crossed below its bar")
	}
	s.SetExtraThresholds(map[string]float32{"x": 0.55, "unknown": 0.1})
	s.SetExtraThresholds(map[string]float32{"x": 0}) // zero is "not sent", ignored
	pushAll(t, s, 1)
	waitFor(t, "a crossing at the new bar", func() bool { return len(got()) == 1 })
	if got()[0].Threshold != 0.55 {
		t.Fatalf("threshold %v", got()[0].Threshold)
	}
}

// Close releases every extra's session, once.
func TestCloseReleasesTheExtras(t *testing.T) {
	c1, c2 := &closeCount{}, &closeCount{}
	s := NewMultiScorer(&fakeInferer{}, 0.5, "p", []Extra{
		{Model: "a", Threshold: 0.5, Cls: &fakeHead{}, Closer: c1},
		{Model: "b", Threshold: 0.5, Cls: &fakeHead{}, Closer: c2}}, nil)
	s.Close()
	s.Close()
	if c1.n != 1 || c2.n != 1 {
		t.Fatalf("closed %d and %d times", c1.n, c2.n)
	}
}

func TestMoreThanMaxExtrasAreRefusedAndReleased(t *testing.T) {
	var extras []Extra
	var closers []*closeCount
	for i := 0; i < MaxExtras+2; i++ {
		c := &closeCount{}
		closers = append(closers, c)
		extras = append(extras, Extra{Model: string(rune('a' + i)), Threshold: 0.5, Cls: &fakeHead{}, Closer: c})
	}
	s := NewMultiScorer(&fakeInferer{}, 0.5, "p", extras, nil)
	if n := len(s.Models()); n != 1+MaxExtras {
		t.Fatalf("%d models scored, want %d", n, 1+MaxExtras)
	}
	if closers[MaxExtras].n != 1 || closers[MaxExtras+1].n != 1 {
		t.Fatal("refused extras were not released")
	}
	s.Close()
}

// With no extras the scorer is the single-classifier one: the legacy
// constructor's callback sees exactly what it always did, and the stats carry
// one classifier entry (the primary) and nothing else new in behaviour.
func TestNoExtrasIsTheSingleClassifierScorer(t *testing.T) {
	inf := &fakeInferer{score: 0.1}
	type cross struct {
		score, thr float32
		at         time.Time
	}
	var mu sync.Mutex
	var got []cross
	s := NewScorer(inf, 0.5, func(score, thr float32, at time.Time) {
		mu.Lock()
		got = append(got, cross{score, thr, at})
		mu.Unlock()
	})
	defer s.Close()
	pushAll(t, s, 20)
	inf.set(0.9, 0)
	pushAll(t, s, 3)
	waitFor(t, "one crossing", func() bool { mu.Lock(); defer mu.Unlock(); return len(got) == 1 })
	mu.Lock()
	if got[0].score != 0.9 || got[0].thr != 0.5 || got[0].at.IsZero() {
		t.Fatalf("crossing %+v", got[0])
	}
	mu.Unlock()
	if m := s.Models(); len(m) != 1 {
		t.Fatalf("models %v", m)
	}
	if st := s.Drain(); len(st.Classifiers) != 1 || !st.Classifiers[0].Primary || st.Crossings != 1 {
		t.Fatalf("stats %+v", st)
	}
}

func TestPlanExtras(t *testing.T) {
	installed := map[string]bool{"hey_princess_mermaid.onnx": true, "hey_grok.onnx": true,
		"hey_wing_nut.onnx": true, "hey_leo_v6.onnx": true}
	exists := func(n string) bool { return installed[n] }
	plan, skipped := PlanExtras("hey_leo_v6", []ExtraModel{
		{Model: "hey_princess_mermaid", Threshold: 0.65, Personal: true},
		{Model: "/app/data/oww_models/hey_grok.onnx", Threshold: 0.65, Personal: true},
		{Model: "hey_leo_v6", Threshold: 0.5},                 // the primary
		{Model: "hey_grok", Threshold: 0.7, Personal: true},   // duplicate
		{Model: "hey_lucas", Threshold: 0.65, Personal: true}, // not installed
		{Model: "hey_wing_nut", Threshold: 0, Personal: true}, // no bar
		{Model: "", Threshold: 0.5},                           // nothing
	}, exists)
	if len(plan) != 2 || plan[0].Model != "hey_princess_mermaid" || plan[1].Model != "hey_grok" ||
		!plan[0].Personal || plan[1].Threshold != 0.65 {
		t.Fatalf("plan %+v", plan)
	}
	if len(skipped) != 5 {
		t.Fatalf("skipped %v", skipped)
	}
	for _, want := range []string{"hey_leo_v6 (already scored)", "hey_grok (already scored)",
		"hey_lucas (not installed)", "hey_wing_nut (threshold", "(no model named)"} {
		found := false
		for _, s := range skipped {
			found = found || strings.Contains(s, want)
		}
		if !found {
			t.Errorf("no skip reason %q in %v", want, skipped)
		}
	}
	if plan, skipped := PlanExtras("p", nil, exists); plan != nil || skipped != nil {
		t.Fatal("no extras must plan nothing")
	}
}

func TestExtrasSigFollowsTheFiles(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("EM_OWW_DIR", dir)
	list := []ExtraModel{{Model: "hey_grok", Threshold: 0.65, Personal: true}}
	if ExtrasSig(nil) != "" {
		t.Fatal("no extras must sign as empty")
	}
	before := ExtrasSig(list)
	if err := writeFile(dir+"/hey_grok.onnx", "x"); err != nil {
		t.Fatal(err)
	}
	if after := ExtrasSig(list); after == before {
		t.Fatal("installing the extra did not change the signature")
	}
	// The threshold changes live; it must not rebuild the scorer.
	moved := []ExtraModel{{Model: "hey_grok", Threshold: 0.8, Personal: true}}
	if ExtrasSig(moved) != ExtrasSig(list) {
		t.Fatal("a threshold change rebuilt the scorer")
	}
}

func writeFile(p, s string) error { return os.WriteFile(p, []byte(s), 0o644) }
