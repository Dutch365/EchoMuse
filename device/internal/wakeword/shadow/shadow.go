// Package shadow scores the wake stream on the device WITHOUT acting on it, so
// on-device detection can be compared against the controller's on the same
// audio before anything depends on it.
//
// The one hard rule: a shadow feature must never be able to damage the real
// audio path. Inference costs ~31ms per 80ms frame on an Echo Dot, and the mic
// goroutine reads 160ms ALSA batches into a ring only 160ms deep — running two
// frames of inference inline would spend 62ms of that budget and risk the
// capture stalls that lose whole batches. So Push only hands the samples to a
// buffered channel and returns; a separate goroutine does the work, and when it
// falls behind, frames are DROPPED AND COUNTED rather than blocking the caller.
// A shadow run that drops frames tells you something useful. One that stutters
// the microphone tells you nothing and costs a working device.
//
// Scoring is otherwise identical to the controller's: the same models, the same
// streaming buffers, the same threshold. Nothing HERE triggers a turn, touches
// the LEDs, or sends audio — it counts, and it reports crossings. Whether a
// crossing goes on to start a turn is owwOnDevice's business and is decided by
// the callback, which is why this package kept its name and its rule after
// on-device triggering shipped: the scorer is the same instrument either way,
// and it must stay unable to damage the audio path in both.
package shadow

import (
	"fmt"
	"io"
	"log"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/wilbowes/EchoMuse/internal/wakeword"
)

// queueFrames is how much audio may be in flight to the scorer goroutine.
// 8 frames is 640ms: enough to ride out a scheduling hiccup or a slow frame,
// short enough that a persistently overloaded device drops promptly instead of
// scoring audio from a second ago and reporting a crossing that has no
// plausible relationship to what was said.
const queueFrames = 8

// DefaultRefractory suppresses repeat crossings after one fires. Wake scores
// stay above threshold for several consecutive frames, so without this a single
// utterance emits a handful of crossings — noise in the logs, and a correlation
// window that matches whichever one happens to be nearest.
const DefaultRefractory = 1500 * time.Millisecond

// Stats is a snapshot of what the scorer has seen. Counters are cumulative
// since the last Drain.
type Stats struct {
	// Frames scored, and Drops that never reached the scorer because it was
	// behind. Drops are the health metric: a nonzero rate means the device
	// cannot keep up and the comparison is running on a subset of the audio.
	Frames uint64
	Drops  uint64
	// NotReady counts frames pushed before the detector had 16 embeddings
	// (~1.28s after a reset). Expected to be small and nonzero.
	NotReady uint64
	// Crossings is how many times the score reached the threshold, after the
	// refractory period is applied.
	Crossings uint64
	// MaxScore is the highest score seen. This is the number that says whether
	// a device is nearly detecting or nowhere close.
	MaxScore float32
	// Threshold is the crossing threshold in force at the end of the window.
	// Reported because the controller cannot judge a non-crossing without it:
	// during playback the controller lowers its own bar to the barge-in
	// threshold, and a device scoring against the normal one was never asked
	// the same question. Without this the comparison records every barge-in as
	// an on-device miss.
	Threshold float32
	// Errors counts inference failures, with the most recent message. An
	// inference error is not fatal here: the scorer keeps going, because
	// losing shadow data is always preferable to losing the audio path.
	Errors  uint64
	LastErr string
	// MaxInferMs and MaxGapMs exist to explain DROPS, which is the one number
	// here nobody has been able to account for: 58 in 925k frames, in discrete
	// steps, on an idle device, with turn bursts / core hotplug / controller
	// redeploys all ruled out by measurement.
	//
	// A drop means the 8-frame (640ms) queue was full, which has exactly two
	// causes and they call for opposite fixes. MaxInferMs is the slowest single
	// score in the window — the CONSUMER stalling. MaxGapMs is the longest gap
	// between frames arriving — the PRODUCER bursting, i.e. the mic pipeline
	// handing over 160ms batches late and in clumps. Without separating them,
	// "the scorer fell behind" is a description rather than a diagnosis.
	//
	// Both are maxima, not averages: a stall is by definition the tail, and an
	// average over a 30s window buries a 700ms event under 375 normal frames.
	MaxInferMs uint32
	MaxGapMs   uint32

	// FeatureUsAvg / FeatureUsMax are the shared mel+embedding stages per
	// scored frame, in microseconds: the cost paid once however many phrases
	// are listened for (HV-63). Means as well as maxima here, unlike the two
	// above: these answer "what does each classifier cost", which is a
	// steady-state question, where the maxima answer "why did it drop".
	FeatureUsAvg uint32
	FeatureUsMax uint32
	// Classifiers is one entry per classifier scoring the shared stream,
	// the primary (owwModel) first, then owwExtraModels in the order given.
	// A canary reads CPU per phrase from these with 1, 2 and 3 loaded.
	Classifiers []ClassifierStats
}

// ClassifierStats is one classifier's share of a reporting window.
type ClassifierStats struct {
	Model    string
	Primary  bool
	Personal bool
	// Threshold is this classifier's own bar at the end of the window. For
	// the primary it is the bar in force (the barge bar during playback),
	// as Stats.Threshold.
	Threshold float32
	// Frames scored, and Crossings this classifier WON (one per wake: when
	// two cross on one frame only the winner counts).
	Frames    uint64
	Crossings uint64
	MaxScore  float32
	// ClassifyUsAvg / ClassifyUsMax: this head alone, microseconds per frame.
	ClassifyUsAvg uint32
	ClassifyUsMax uint32
	Errors        uint64
}

// Crossing is one wake word crossing, as the scorer reports it.
//
// At is when the crossing frame was CAPTURED; Threshold is the bar actually
// cleared (the barge bar during playback). Model is the
// classifier stem that won the frame; Primary is true for owwModel's own
// classifier. Personal marks an extra the controller listed as a personal
// phrase: the device draws no ring for it.
type Crossing struct {
	Score     float32
	Threshold float32
	At        time.Time
	Model     string
	Primary   bool
	Personal  bool
}

// Extra is a classifier scored beside the primary on the same embeddings
// (owwExtraModels, HV-63). Threshold is its own bar; during playback the
// barge bar applies to it as it does to the primary (HV-389).
type Extra struct {
	Model     string
	Threshold float32
	Personal  bool
	Cls       wakeword.Classifier
	// Closer releases Cls's session, if it owns one. Nil in tests.
	Closer io.Closer
}

// MaxExtras bounds owwExtraModels on the device. Hey Leo plus three personal
// phrases plus one slot (HV-63 §12) is the most the house plans; each extra
// costs CPU on every frame forever, so a longer list is refused, not scored.
const MaxExtras = 4

// classTally accumulates one classifier's window. Guarded by Scorer.mu.
type classTally struct {
	frames, crossings, errors uint64
	maxScore                  float32
	usSum                     uint64
	usMax                     uint32
}

// candidate is one classifier that cleared its bar on a frame.
type candidate struct {
	idx       int // 0 = primary, 1.. = extras[idx-1]
	score     float32
	threshold float32
	at        time.Time
	low       bool // threshold is the barge bar, reached on two frames
}

// pickWinner chooses between classifiers that crossed on the SAME frame: the
// highest score relative to its own bar. Raw scores are never compared across
// models (a head trained to sit at 0.9 is not more sure than one at 0.6). A
// tie keeps the earlier candidate, so the primary wins an exact tie.
func pickWinner(cands []candidate) (candidate, bool) {
	if len(cands) == 0 {
		return candidate{}, false
	}
	best := cands[0]
	for _, c := range cands[1:] {
		if ratio(c) > ratio(best) {
			best = c
		}
	}
	return best, true
}

// mergeHeld adds last frame's held candidates to this frame's. A classifier in
// both keeps the capture time of its own first frame and the better of its two
// scores, so a held word that is still rising is judged on what it reached.
// The result is in classifier order, for pickWinner's tie rule.
func mergeHeld(held, cands []candidate) []candidate {
	out := slices.Clone(held)
	for _, c := range cands {
		i := slices.IndexFunc(out, func(h candidate) bool { return h.idx == c.idx })
		if i < 0 {
			out = append(out, c)
			continue
		}
		c.at = out[i].at
		if ratio(c) > ratio(out[i]) {
			out[i] = c
		}
	}
	slices.SortFunc(out, func(a, b candidate) int { return a.idx - b.idx })
	return out
}

func ratio(c candidate) float64 {
	if c.threshold <= 0 {
		return float64(c.score) * 1e9 // cannot happen through config; never divides by zero
	}
	return float64(c.score) / float64(c.threshold)
}

// Scorer runs a Detector over pushed audio on its own goroutine.
type Scorer struct {
	det       *wakeword.Detector
	threshold float32
	// bargeThreshold is used instead of threshold while the speaker is
	// streaming, mirroring the controller's own effective threshold. Zero
	// disables the behaviour, so a controller that never sends one leaves the
	// scorer exactly as it was.
	bargeThreshold float32
	speakerActive  func() bool
	refract        time.Duration
	onCross        func(Crossing)

	// primaryModel is the primary classifier's stem, for Crossing.Model and
	// the stats. Empty when the scorer was built without one (tests).
	primaryModel string
	// extras are scored on every ready frame after the primary, from the
	// same embedding window. Fixed at construction; only their thresholds
	// change (extraThr, under mu). extraAbove is each one's prevAbove, reset
	// with it. Nil when owwExtraModels is empty, and
	// then every path below is the single-classifier one, unchanged.
	extras     []Extra
	extraThr   []float32
	extraAbove []bool
	// held is the last frame's crossings at the barge bar, kept back one frame
	// while another classifier waited for its second (see run). Scorer
	// goroutine only.
	held []candidate
	// tallies[0] is the primary, tallies[i+1] extras[i]. Under mu.
	tallies []classTally
	featUs  uint64
	featMax uint32
	featN   uint64

	ch   chan queued
	done chan struct{}
	stop sync.Once
	// quit ends the scorer goroutine. Close must NOT close `ch`: the mic
	// goroutine captures the scorer pointer once per stream (see
	// DataClient.startMicStream) and keeps pushing to it, so closing the
	// channel it sends on panics the process on the next 80ms frame.
	quit chan struct{}
	// closed makes enqueue a no-op after Close. Not required for safety once
	// `ch` is never closed — a send into a buffered channel nobody reads is
	// harmless — but it stops a dead scorer silently accruing drop counts.
	closed atomic.Bool

	// closer releases the inference engine, when one owns resources (the ORT
	// sessions). Nil for an injected Inferer, e.g. in tests.
	closer io.Closer
	// info describes the loaded engine for logging: runtime version, model,
	// whether XNNPACK attached. Set once at construction, never mutated.
	info string
	// skipped lists the extras Open left out, and why. Set once.
	skipped []string

	// Maxima are atomics rather than mutex-guarded state because they are
	// written on the two hot paths: the mic goroutine (gap) and the scorer
	// goroutine (inference). Push must stay lock-free — it runs on the mic
	// path, which has a hard 160ms deadline and a ring only 160ms deep.
	maxInferMs atomic.Int64
	maxGapMs   atomic.Int64
	// lastPush is touched ONLY by the producer. Push is called from the mic
	// goroutine alone, so this needs no synchronisation of its own; putting it
	// under the mutex would add contention to the path this design exists to
	// keep clear.
	lastPush time.Time

	mu        sync.Mutex
	stats     Stats
	ready     bool
	lastCross time.Time
	// prevAbove is whether the previous scored frame cleared the bar in force,
	// for the two-frame rule at the barge-in bar, and prevAt its capture time.
	prevAbove bool
	prevAt    time.Time
	// The barge window: frames scored at the barge-in bar since the last
	// TakeBargeWindow, and the highest score among them. The answer to "did
	// barge-in nearly fire, or was it nowhere close" — the controller's
	// barge watcher logged exactly this, and a privately listening Echo
	// gives the watcher nothing to score.
	bargePeak   float32
	bargeFrames uint64
	bargeBar    float32
	// resetReq is consumed by the scorer goroutine rather than acted on by
	// the caller, because Detector is not safe for concurrent use and the
	// caller is a different goroutine.
	resetReq bool

	// Bench trace: the per-frame scores around every frame at or above
	// traceFloor, logged as one line, to choose between a higher bar and a
	// longer run of frames for wakes over music. Scorer goroutine only.
	traceLabel func() string
	hist       []float32
	trace      *scoreTrace
}

// traceFloor is below every bar in use, so near-misses are traced as well as
// crossings; tracePre/tracePost are frames (80ms) either side of the trigger.
const (
	traceFloor = 0.15
	tracePre   = 12
	tracePost  = 12
)

type scoreTrace struct {
	label   string
	bar     float32
	pre     []float32
	post    []float32
	crossed bool
}

// SetTraceLabel enables the bench score trace; label names what the speaker
// is playing at the trigger frame.
func (s *Scorer) SetTraceLabel(label func() string) {
	s.mu.Lock()
	s.traceLabel = label
	s.mu.Unlock()
}

// traceFrame is called with mu held, once per scored frame.
func (s *Scorer) traceFrame(score, bar float32, crossed bool) {
	if s.traceLabel == nil {
		return
	}
	if t := s.trace; t != nil {
		t.post = append(t.post, score)
		t.crossed = t.crossed || crossed
		if len(t.post) >= tracePost {
			var b strings.Builder
			for _, v := range t.pre {
				fmt.Fprintf(&b, " %.3f", v)
			}
			b.WriteString(" |")
			for _, v := range t.post {
				fmt.Fprintf(&b, " %.3f", v)
			}
			log.Printf("[shadow] trace %s bar=%.2f crossed=%v:%s", t.label, t.bar, t.crossed, b.String())
			s.trace = nil
		}
	} else if score >= traceFloor {
		s.trace = &scoreTrace{
			label:   s.traceLabel(),
			bar:     bar,
			pre:     append([]float32(nil), s.hist...),
			post:    []float32{score},
			crossed: crossed,
		}
	}
	s.hist = append(s.hist, score)
	if len(s.hist) > tracePre {
		s.hist = s.hist[1:]
	}
}

// NewScorer starts a scorer. onCross is called from the scorer goroutine when
// the score reaches threshold, so it must not block — the controller-bound
// send it wraps is buffered for that reason.
//
// `at` is when the crossing frame was CAPTURED (handed to Push), not when
// inference finished: the queue can hold 640ms, and both the arbitration age
// and where a private-listening session starts are measured from capture.
//
// It receives the threshold actually crossed, which during playback is the
// lower barge-in bar. Reported from here rather than re-derived by the caller
// because this is the only place that knows: the bar depends on whether the
// speaker was streaming at the instant the frame was SCORED, and by the time a
// callback asks, playback may have ended.
func NewScorer(inf wakeword.Inferer, threshold float32, onCross func(score, threshold float32, at time.Time)) *Scorer {
	var cb func(Crossing)
	if onCross != nil {
		cb = func(c Crossing) { onCross(c.Score, c.Threshold, c.At) }
	}
	return NewMultiScorer(inf, threshold, "", nil, cb)
}

// NewMultiScorer is NewScorer with extra classifiers on the same embedding
// stream (HV-63) and a callback that is told which one crossed. primary is
// the primary classifier's stem, reported as Crossing.Model. With no extras
// it behaves exactly as NewScorer.
func NewMultiScorer(inf wakeword.Inferer, threshold float32, primary string,
	extras []Extra, onCross func(Crossing)) *Scorer {
	s := &Scorer{
		det:          wakeword.New(inf),
		threshold:    threshold,
		refract:      DefaultRefractory,
		onCross:      onCross,
		primaryModel: primary,
		ch:           make(chan queued, queueFrames),
		done:         make(chan struct{}),
		quit:         make(chan struct{}),
	}
	if len(extras) > MaxExtras {
		for _, e := range extras[MaxExtras:] {
			log.Printf("[shadow] extra wake word %q not scored: more than %d extras", e.Model, MaxExtras)
			if e.Closer != nil {
				_ = e.Closer.Close()
			}
		}
		extras = extras[:MaxExtras]
	}
	for _, e := range extras {
		if e.Cls == nil {
			continue
		}
		s.extras = append(s.extras, e)
		s.extraThr = append(s.extraThr, e.Threshold)
	}
	s.extraAbove = make([]bool, len(s.extras))
	s.tallies = make([]classTally, 1+len(s.extras))
	go s.run()
	return s
}

// Models lists the classifiers this scorer runs, primary first.
func (s *Scorer) Models() []string {
	out := []string{s.primaryModel}
	for _, e := range s.extras {
		out = append(out, e.Model)
	}
	return out
}

// SetExtraThresholds updates the extras' own bars by model stem. A stem the
// scorer does not run is ignored; a non-positive bar is ignored (zero is
// "not sent" on this wire, and a bar of zero would fire on silence).
func (s *Scorer) SetExtraThresholds(byModel map[string]float32) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i, e := range s.extras {
		if t, ok := byModel[e.Model]; ok && t > 0 {
			s.extraThr[i] = t
		}
	}
}

// SetThreshold updates the crossing threshold, which the controller can change
// at any time via a config push.
func (s *Scorer) SetThreshold(t float32) {
	s.mu.Lock()
	s.threshold = t
	s.mu.Unlock()
}

// SetBargeThreshold sets the threshold used while the speaker is streaming, and
// the predicate for "is it streaming". Pass 0 (or a nil predicate) to score
// against the normal threshold at all times.
//
// This mirrors the controller: echo at the mic is ~25dB louder than the person,
// so speech-over-TTS scores are depressed and the controller drops its bar to
// bargeInThreshold during playback. A device that did not do the same would
// disagree with the controller on every barge-in — and did, which is how this
// was found.
func (s *Scorer) SetBargeThreshold(t float32, active func() bool) {
	s.mu.Lock()
	s.bargeThreshold = t
	s.speakerActive = active
	s.mu.Unlock()
}

// bargeBarLocked is the barge bar if it is in force now, else 0. Asked once
// per frame, so every classifier is scored under the same answer. Caller
// holds mu.
func (s *Scorer) bargeBarLocked() float32 {
	if s.bargeThreshold > 0 && s.speakerActive != nil && s.speakerActive() {
		return s.bargeThreshold
	}
	return 0
}

// lowered is a classifier's bar given bargeBarLocked's answer. The barge bar
// only ever lowers a bar, never raises one; low says that it did.
func lowered(own, bargeBar float32) (bar float32, low bool) {
	if bargeBar > 0 && bargeBar < own {
		return bargeBar, true
	}
	return own, false
}

// Push queues one chunk of 16kHz mono PCM. It never blocks and never fails:
// if the scorer is behind, the frame is dropped and counted.
//
// The samples are COPIED, because the mic pipeline reuses its buffers between
// periods. One 2.5KB allocation per 80ms is immaterial next to the inference
// it feeds, and the alternative — a buffer pool shared across goroutines — is
// a lifetime bug waiting to happen on the audio path.
func (s *Scorer) Push(samples []int16) {
	cp := make([]int16, len(samples))
	copy(cp, samples)
	s.enqueue(cp, time.Now())
}

// PushBytes is Push for little-endian S16 bytes, which is what the mic
// pipeline carries. An odd trailing byte cannot happen (frames are whole
// samples) and is dropped rather than silently shifting every sample after it.
func (s *Scorer) PushBytes(b []byte) { s.PushBytesAt(b, time.Now()) }

// PushBytesAt is PushBytes with the frame's capture time supplied by the
// caller, so the scorer and the listen gate stamp a frame identically.
func (s *Scorer) PushBytesAt(b []byte, at time.Time) {
	n := len(b) / 2
	if n == 0 {
		return
	}
	cp := make([]int16, n)
	for i := 0; i < n; i++ {
		cp[i] = int16(uint16(b[2*i]) | uint16(b[2*i+1])<<8)
	}
	s.enqueue(cp, at)
}

// queued is one frame and its capture time.
type queued struct {
	pcm []int16
	at  time.Time
}

// enqueue is the only path into the scorer, and the only place a drop can
// happen — deliberately one place, so "never block the audio path" is a
// property of one function rather than a convention.
func (s *Scorer) enqueue(cp []int16, at time.Time) {
	// A closed scorer still receives frames: the mic goroutine holds the
	// pointer it captured when the stream started, and a config push can
	// replace and close it mid-stream.
	if s.closed.Load() {
		return
	}
	// Producer cadence, measured here rather than in Push/PushBytes so both
	// entry points are covered by one site — the same reason drops are counted
	// in exactly one place.
	if now := time.Now(); !s.lastPush.IsZero() {
		if ms := now.Sub(s.lastPush).Milliseconds(); ms > s.maxGapMs.Load() {
			s.maxGapMs.Store(ms)
		}
		s.lastPush = now
	} else {
		s.lastPush = now
	}

	select {
	case s.ch <- queued{pcm: cp, at: at}:
	default:
		s.mu.Lock()
		s.stats.Drops++
		s.mu.Unlock()
	}
}

// Ready reports whether the detector has accumulated enough embeddings to
// score (~1.28s of audio). Exposed through the mutex rather than by reading the
// Detector, which belongs to the scorer goroutine and is not safe to touch from
// anywhere else — worth having so a log line can distinguish "no crossings
// because the room was quiet" from "no crossings because it never warmed up".
func (s *Scorer) Ready() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.ready
}

// Reset asks the scorer to clear its streaming state, for when the mic stream
// restarts — audio from before a gap must not contribute to a score after it.
// Applied by the scorer goroutine, since Detector is single-goroutine.
func (s *Scorer) Reset() {
	s.mu.Lock()
	s.resetReq = true
	s.mu.Unlock()
}

// Drain returns the accumulated stats and zeroes the counters, so the caller
// can attach them to a periodic report. MaxScore resets too: it is the maximum
// within a reporting window, not since boot, which is what makes a series of
// them readable.
func (s *Scorer) Drain() Stats {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := s.stats
	s.stats = Stats{}
	out.MaxInferMs = uint32(s.maxInferMs.Swap(0))
	out.MaxGapMs = uint32(s.maxGapMs.Swap(0))
	if s.featN > 0 {
		out.FeatureUsAvg = uint32(s.featUs / s.featN)
	}
	out.FeatureUsMax = s.featMax
	s.featUs, s.featN, s.featMax = 0, 0, 0
	out.Classifiers = make([]ClassifierStats, len(s.tallies))
	for i := range s.tallies {
		t := &s.tallies[i]
		cs := ClassifierStats{
			Frames: t.frames, Crossings: t.crossings, MaxScore: t.maxScore,
			ClassifyUsMax: t.usMax, Errors: t.errors,
		}
		if t.frames > 0 {
			cs.ClassifyUsAvg = uint32(t.usSum / t.frames)
		}
		if i == 0 {
			cs.Model, cs.Primary, cs.Threshold = s.primaryModel, true, out.Threshold
		} else {
			e := s.extras[i-1]
			cs.Model, cs.Personal, cs.Threshold = e.Model, e.Personal, s.extraThr[i-1]
		}
		out.Classifiers[i] = cs
		*t = classTally{}
	}
	return out
}

// TakeBargeWindow returns and resets the barge window: how many frames were
// scored at the barge-in bar, the highest score among them, and the bar.
// frames is 0 when the bar never applied (barge-in off, or nothing played).
func (s *Scorer) TakeBargeWindow() (peak, bar float32, frames uint64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	peak, bar, frames = s.bargePeak, s.bargeBar, s.bargeFrames
	s.bargePeak, s.bargeFrames = 0, 0
	return
}

// Info describes the loaded inference engine, for a log line at startup.
func (s *Scorer) Info() string { return s.info }

// Close stops the scorer goroutine and releases the inference engine. Safe to
// call more than once: it runs both on a config change and at shutdown, and
// those can overlap.
func (s *Scorer) Close() {
	s.stop.Do(func() {
		s.closed.Store(true)
		close(s.quit)
		<-s.done
		// After the goroutine has exited, so no inference is in flight.
		if s.closer != nil {
			_ = s.closer.Close()
		}
		for _, e := range s.extras {
			if e.Closer != nil {
				_ = e.Closer.Close()
			}
		}
	})
}

func (s *Scorer) run() {
	defer close(s.done)
	for {
		var q queued
		select {
		case <-s.quit:
			return
		case q = <-s.ch:
		}
		pcm := q.pcm
		s.mu.Lock()
		reset := s.resetReq
		s.resetReq = false
		bargeBar := s.bargeBarLocked()
		threshold, lowBar := lowered(s.threshold, bargeBar)
		s.stats.Threshold = threshold
		s.mu.Unlock()

		if reset {
			s.det.Reset()
			s.mu.Lock()
			s.ready = false
			s.prevAbove = false
			clear(s.extraAbove)
			s.held = nil
			s.hist, s.trace = nil, nil
			s.mu.Unlock()
		}

		t0 := time.Now()
		if _, err := s.det.Push(pcm); err != nil {
			s.recordErr(err)
			continue
		}
		tFeat := time.Now()
		if !s.det.Ready() {
			s.mu.Lock()
			s.stats.Frames++
			s.stats.NotReady++
			s.mu.Unlock()
			continue
		}
		s.mu.Lock()
		s.ready = true
		s.mu.Unlock()
		score, err := s.det.Score()
		if err != nil {
			s.recordErr(err)
			continue
		}
		tPrimary := time.Now()
		// The extras read the window the primary just scored. An extra that
		// fails is counted against itself and skipped for this frame; the
		// primary's score above stands whatever they do.
		var xScores []float32
		var xUs []uint32
		var xErr []error
		if len(s.extras) > 0 {
			xScores = make([]float32, len(s.extras))
			xUs = make([]uint32, len(s.extras))
			xErr = make([]error, len(s.extras))
			for i, e := range s.extras {
				tx := time.Now()
				xScores[i], xErr[i] = s.det.ScoreWith(e.Cls)
				xUs[i] = usSince(tx)
			}
		}

		now := time.Now()
		// Feature extraction plus classification: the whole cost of one frame,
		// which is what has to fit inside the queue's 640ms of slack. With
		// extras loaded, all of their heads are inside it too.
		if ms := now.Sub(t0).Milliseconds(); ms > s.maxInferMs.Load() {
			s.maxInferMs.Store(ms)
		}
		s.mu.Lock()
		s.stats.Frames++
		if score > s.stats.MaxScore {
			s.stats.MaxScore = score
		}
		s.tallyFeat(uint32(tFeat.Sub(t0).Microseconds()))
		s.tallyClass(0, score, uint32(tPrimary.Sub(tFeat).Microseconds()), nil)
		// At the barge-in bar a single frame is not enough: that bar sits ~10x
		// below the wake threshold and scores the assistant's own voice, and
		// one frame there cut long answers off mid-sentence. Two consecutive
		// frames, the same rule as the controller's em_barge.decide.
		if lowBar {
			s.bargeFrames++
			s.bargeBar = threshold
			if score > s.bargePeak {
				s.bargePeak = score
			}
		}
		above := score >= threshold
		refractory := now.Sub(s.lastCross) < s.refract
		crossed := above && (!lowBar || s.prevAbove) && !refractory
		// A crossing at the barge bar is dated from the first of its two
		// frames (docs/listening.md). Dated from the second, the session
		// started a frame late and lost "st" of "stop" (VVV, 2026-10-23).
		prevAt := s.prevAt
		at := q.at
		if crossed && lowBar {
			at = prevAt
		}
		// rising: some classifier, primary or extra, is over the barge bar on
		// its first frame, so it cannot be a candidate until the next one.
		rising := above && lowBar && !s.prevAbove
		s.prevAbove, s.prevAt = above, q.at

		// Every classifier that cleared its bar on THIS frame is a candidate;
		// one wins (pickWinner). An extra follows the primary's rule exactly,
		// per head: its own bar on one frame, or over playback the barge bar
		// on two, dated from the first (HV-389). The refractory is shared, so
		// one utterance is one wake whichever head heard it.
		var cands []candidate
		if crossed {
			cands = append(cands, candidate{idx: 0, score: score, threshold: threshold, at: at, low: lowBar})
		}
		for i := range s.extras {
			if xErr[i] != nil {
				s.extraAbove[i] = false
				s.tallyClass(i+1, 0, xUs[i], xErr[i])
				continue
			}
			s.tallyClass(i+1, xScores[i], xUs[i], nil)
			bar, low := lowered(s.extraThr[i], bargeBar)
			xAbove := bar > 0 && xScores[i] >= bar
			if xAbove && (!low || s.extraAbove[i]) && !refractory {
				xAt := q.at
				if low {
					xAt = prevAt
				}
				cands = append(cands, candidate{idx: i + 1, score: xScores[i], threshold: bar, at: xAt, low: low})
			}
			rising = rising || (xAbove && low && !s.extraAbove[i])
			s.extraAbove[i] = xAbove
		}
		// The two frames are counted per head, so a weak word one frame ahead
		// would fire and its refractory would swallow a far stronger one on
		// its first frame. First-frame scores cannot settle it: a real word
		// may still be rising through the bar (0.26, then 0.95). So a crossing
		// at the barge bar is held for one frame whenever any other classifier
		// is on its first, whichever of them is the primary, and the higher
		// ratio then wins. Held once, it is decided on the next scored frame
		// whatever else has started by then, so holds never chain. With
		// nothing else rising there is no hold.
		wasHeld := len(s.held) > 0
		cands = mergeHeld(s.held, cands)
		s.held = nil
		win, fired := pickWinner(cands)
		if fired && win.low && rising && !wasHeld {
			s.held, fired = cands, false
		}
		if fired {
			s.stats.Crossings++
			s.tallies[win.idx].crossings++
			s.lastCross = now
		}
		s.traceFrame(score, threshold, crossed)
		s.mu.Unlock()

		if fired && s.onCross != nil {
			c := Crossing{Score: win.score, Threshold: win.threshold, At: win.at,
				Model: s.primaryModel, Primary: true}
			if win.idx > 0 {
				e := s.extras[win.idx-1]
				c.Model, c.Primary, c.Personal = e.Model, false, e.Personal
			}
			s.onCross(c)
		}
	}
}

// tallyFeat records the shared stages' cost for one frame. Caller holds mu.
func (s *Scorer) tallyFeat(us uint32) {
	s.featUs += uint64(us)
	s.featN++
	if us > s.featMax {
		s.featMax = us
	}
}

// tallyClass records one classifier's frame. Caller holds mu.
func (s *Scorer) tallyClass(i int, score float32, us uint32, err error) {
	t := &s.tallies[i]
	t.frames++
	t.usSum += uint64(us)
	if us > t.usMax {
		t.usMax = us
	}
	if err != nil {
		t.errors++
		s.stats.Errors++
		s.stats.LastErr = fmt.Sprintf("%s: %v", s.extras[i-1].Model, err)
		return
	}
	if score > t.maxScore {
		t.maxScore = score
	}
}

func usSince(t time.Time) uint32 { return uint32(time.Since(t).Microseconds()) }

// recordErr counts a frame that could not be scored. Crossings held for that
// frame are dropped: the comparison they waited for never happened.
func (s *Scorer) recordErr(err error) {
	s.mu.Lock()
	s.held = nil
	s.stats.Frames++
	s.stats.Errors++
	s.stats.LastErr = err.Error()
	s.mu.Unlock()
}
