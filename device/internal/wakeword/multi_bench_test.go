package wakeword

import (
	"math"
	"testing"
)

// mlpHead stands in for an openWakeWord classifier head on the host: the
// default architecture's shape (flatten 16x96, dense 32, ReLU, dense 32,
// ReLU, dense 1, sigmoid), in plain Go with fixed weights. It is not the
// model; it gives each head a realistic amount of arithmetic so the benchmark
// below measures something other than a function call.
type mlpHead struct{ w1, w2, w3 []float32 }

func newMLPHead(seed uint64) *mlpHead {
	next := func() float32 {
		seed = seed*6364136223846793005 + 1442695040888963407
		return float32(int64(seed>>33)%2001-1000) / 50000
	}
	h := &mlpHead{
		w1: make([]float32, FeatWindow*FeatDim*32),
		w2: make([]float32, 32*32),
		w3: make([]float32, 32),
	}
	for _, w := range [][]float32{h.w1, h.w2, h.w3} {
		for i := range w {
			w[i] = next()
		}
	}
	return h
}

func (h *mlpHead) Classify(feats []float32) (float32, error) {
	var a, b [32]float32
	for j := 0; j < 32; j++ {
		var s float32
		row := h.w1[j*len(feats) : (j+1)*len(feats)]
		for i, x := range feats {
			s += row[i] * x
		}
		a[j] = float32(math.Max(0, float64(s)))
	}
	for j := 0; j < 32; j++ {
		var s float32
		for i := 0; i < 32; i++ {
			s += h.w2[j*32+i] * a[i]
		}
		b[j] = float32(math.Max(0, float64(s)))
	}
	var s float32
	for i := 0; i < 32; i++ {
		s += h.w3[i] * b[i]
	}
	return float32(1 / (1 + math.Exp(-float64(s)))), nil
}

// fixtureInferer replays the golden capture's model outputs without checking
// its inputs: the benchmark wants the buffering's cost, not its assertions.
type fixtureInferer struct {
	recs []record
	i    int
	head *mlpHead
}

func (f *fixtureInferer) Melspec([]float32) ([]float32, int, error) {
	r := f.recs[f.i%len(f.recs)]
	return r.melOut, len(r.melOut) / MelBins, nil
}

func (f *fixtureInferer) Embed([]float32) ([]float32, error) {
	return f.recs[f.i%len(f.recs)].emb, nil
}

func (f *fixtureInferer) Classify(feats []float32) (float32, error) { return f.head.Classify(feats) }

// BenchmarkScoreClassifiers (HV-63): one Push of the shared mel+embedding
// stream, then the primary and 0-3 extra heads on the same window, for 1, 2,
// 3 and 4 classifiers. The feature models are replayed from the fixture, so
// what grows from n=1 to n=4 is the heads and the plumbing between them; the
// ONNX Runtime version of this is ort.BenchmarkClassifiers, and the device's
// own number comes from tools/oww_probe -extra and the stats tick.
func BenchmarkScoreClassifiers(b *testing.B) {
	raw := loadFixture(b)
	for n := 1; n <= 4; n++ {
		b.Run("classifiers="+string(rune('0'+n)), func(b *testing.B) {
			inf := &fixtureInferer{recs: raw, head: newMLPHead(1)}
			extras := make([]Classifier, n-1)
			for k := range extras {
				extras[k] = newMLPHead(uint64(k + 2))
			}
			d := New(inf)
			audio := make([]int16, ChunkSamples)
			for i := 0; i < FeatWindow+2; i++ {
				inf.i = i
				if _, err := d.Push(audio); err != nil {
					b.Fatal(err)
				}
			}
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				inf.i = i
				if _, err := d.Push(audio); err != nil {
					b.Fatal(err)
				}
				if _, err := d.Score(); err != nil {
					b.Fatal(err)
				}
				for _, c := range extras {
					if _, err := d.ScoreWith(c); err != nil {
						b.Fatal(err)
					}
				}
			}
		})
	}
}

// TestScoreWithSeesTheWindowScoreSees: every head reads the same 16x96
// window Score hands the primary, and reading it changes nothing.
func TestScoreWithSeesTheWindowScoreSees(t *testing.T) {
	recs := loadFixture(t)
	inf := &replayInferer{t: t, recs: recs}
	d := New(inf)
	spy := &windowSpy{}
	audio := make([]int16, ChunkSamples)
	for i := range recs {
		inf.i = i
		if _, err := d.Push(audio); err != nil {
			t.Fatal(err)
		}
		if !d.Ready() {
			if _, err := d.ScoreWith(spy); err != ErrNotReady {
				t.Fatalf("chunk %d: ScoreWith before ready: %v", i, err)
			}
			continue
		}
		if _, err := d.ScoreWith(spy); err != nil {
			t.Fatal(err)
		}
		if _, err := d.Score(); err != nil {
			t.Fatal(err)
		}
		if got := inf.gotFeatFNV[len(inf.gotFeatFNV)-1]; got != spy.last {
			t.Fatalf("chunk %d: the extra saw %x, the primary %x", i, spy.last, got)
		}
	}
}

type windowSpy struct{ last uint64 }

func (w *windowSpy) Classify(feats []float32) (float32, error) {
	w.last = fnv1a(feats)
	return 0, nil
}
