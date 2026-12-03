package ort_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/wilbowes/EchoMuse/internal/wakeword"
	"github.com/wilbowes/EchoMuse/internal/wakeword/fixture"
	"github.com/wilbowes/EchoMuse/internal/wakeword/ort"
)

// HV-63: a classifier loaded on its own scores exactly as the Inferer's own
// classifier does on the same window — the premise of scoring extra phrases
// on the primary's embedding stream. Runs where the ORT tests run (see
// models()); skips otherwise.
func TestAClassifierSessionScoresAsTheInfererDoes(t *testing.T) {
	inf := newInferer(t)
	lib, m := models(t)
	rt, err := ort.Open(lib)
	if err != nil {
		t.Fatal(err)
	}
	cls, err := rt.NewClassifier(m.Classifier, ort.DefaultOptions())
	if err != nil {
		t.Fatalf("NewClassifier: %v", err)
	}
	defer cls.Close()
	fx := loadFixture(t)
	want, err := inf.Classify(fx.ClsProbeIn)
	if err != nil {
		t.Fatal(err)
	}
	got, err := cls.Classify(fx.ClsProbeIn)
	if err != nil {
		t.Fatal(err)
	}
	if got != want {
		t.Fatalf("session %v, inferer %v", got, want)
	}

	// And through a Detector: ScoreWith on the shared window equals Score.
	d := wakeword.New(inf)
	for i := range fx.Records {
		if _, err := d.Push(fx.Chunk(i)); err != nil {
			t.Fatal(err)
		}
		if !d.Ready() {
			continue
		}
		a, err1 := d.Score()
		b, err2 := d.ScoreWith(cls)
		if err1 != nil || err2 != nil || a != b {
			t.Fatalf("chunk %d: Score %v (%v), ScoreWith %v (%v)", i, a, err1, b, err2)
		}
	}
}

func TestAClassifierSessionRefusesWhatIsNotOne(t *testing.T) {
	lib, m := models(t)
	rt, err := ort.Open(lib)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := rt.NewClassifier(filepath.Join(t.TempDir(), "absent.onnx"), ort.DefaultOptions()); err == nil {
		t.Fatal("a missing file loaded")
	}
	if _, err := rt.NewClassifier(m.Classifier, ort.Options{}); err == nil ||
		!strings.Contains(err.Error(), "Threads") {
		t.Fatalf("zero threads: %v", err)
	}
	// The embedding model loads, but its output is 96 values, not a score:
	// refused at Classify rather than scored on its first value.
	emb, err := rt.NewClassifier(m.Embedding, ort.DefaultOptions())
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	defer emb.Close()
	if _, err := emb.Classify(make([]float32, wakeword.FeatWindow*wakeword.FeatDim)); err == nil {
		t.Fatal("the embedding model was scored as a classifier")
	}
	emb.Close()
	if _, err := emb.Classify(make([]float32, wakeword.FeatWindow*wakeword.FeatDim)); err != ort.ErrClosed {
		t.Fatalf("after Close: %v", err)
	}
}

// BenchmarkClassifiers is what each extra phrase costs on real ONNX Runtime:
// one 80ms frame of the shared pipeline (melspectrogram, embedding) plus 1, 2,
// 3 and 4 classifier heads on the same window. The heads are the configured
// classifier loaded again, or the models in EM_OWW_EXTRA (comma separated).
// Read ns/op against the 80ms frame budget, and the difference between n=1
// and n=4 as the cost of three extra phrases. On the host this says little
// about the Echo; cross-compile the test binary for the device, or use
// tools/oww_probe -extra, for the number that matters.
func BenchmarkClassifiers(b *testing.B) {
	lib := os.Getenv("EM_ORT_LIB")
	dir := os.Getenv("EM_OWW_MODELS")
	clsPath := os.Getenv("EM_OWW_CLASSIFIER")
	if lib == "" || dir == "" || clsPath == "" {
		b.Skip("set EM_ORT_LIB, EM_OWW_MODELS and EM_OWW_CLASSIFIER")
	}
	fx, err := fixture.LoadORT("../testdata/ort_fixture.bin")
	if err != nil {
		b.Fatal(err)
	}
	rt, err := ort.Open(lib)
	if err != nil {
		b.Fatal(err)
	}
	inf, err := rt.NewInferer(ort.Models{
		Melspec:         filepath.Join(dir, "melspectrogram.onnx"),
		Embedding:       filepath.Join(dir, "embedding_model.onnx"),
		Classifier:      clsPath,
		EmbeddingStream: os.Getenv("EM_OWW_STREAM"),
	}, ort.DefaultOptions())
	if err != nil {
		b.Fatal(err)
	}
	defer inf.Close()
	extraPaths := []string{clsPath, clsPath, clsPath}
	if v := os.Getenv("EM_OWW_EXTRA"); v != "" {
		extraPaths = strings.Split(v, ",")
	}
	var extras []*ort.ClassifierSession
	for _, p := range extraPaths {
		c, err := rt.NewClassifier(strings.TrimSpace(p), ort.DefaultOptions())
		if err != nil {
			b.Fatal(err)
		}
		defer c.Close()
		extras = append(extras, c)
	}
	for n := 1; n <= 1+len(extras) && n <= 4; n++ {
		b.Run(benchName(n), func(b *testing.B) {
			d := wakeword.New(inf)
			for i := 0; i < wakeword.FeatWindow+2; i++ { // warm the window
				if _, err := d.Push(fx.Chunk(i % len(fx.Records))); err != nil {
					b.Fatal(err)
				}
			}
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				if _, err := d.Push(fx.Chunk(i % len(fx.Records))); err != nil {
					b.Fatal(err)
				}
				if _, err := d.Score(); err != nil {
					b.Fatal(err)
				}
				for _, c := range extras[:n-1] {
					if _, err := d.ScoreWith(c); err != nil {
						b.Fatal(err)
					}
				}
			}
		})
	}
}

func benchName(n int) string {
	return "classifiers=" + string(rune('0'+n))
}
