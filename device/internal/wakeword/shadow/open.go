package shadow

import (
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"

	"github.com/wilbowes/EchoMuse/internal/wakeword/ort"
)

// DefaultDir is where the ONNX Runtime library and the models live on the
// device. Overridable with EM_OWW_DIR, mainly so the same binary can be
// pointed at a scratch directory while iterating.
//
// The library is NOT part of the firmware: it is 12.3MB, it changes far less
// often than the binary, and embedding it would double both the OTA payload and
// the space taken by the A/B slots. It is installed out of band, and its
// absence is an ordinary, expected condition — see Open.
const DefaultDir = "/data/local/share/echomuse/oww"

// Dir returns the configured model directory.
func Dir() string {
	if d := os.Getenv("EM_OWW_DIR"); d != "" {
		return d
	}
	return DefaultDir
}

// ModelStem turns the controller's owwModel value into the classifier filename
// stem, mirroring em_oww_models.prediction_key EXACTLY.
//
// That value is a bare name for built-in models ("hey_mycroft_v0.1") and a file
// PATH for custom ones. Python's rule is: strip to the filename stem only when
// the value ends in ".onnx", otherwise pass it through untouched.
//
// The untouched case is the whole point, and getting it wrong is not
// hypothetical — an earlier version used filepath.Ext, which sees ".1" as the
// extension of "hey_mycroft_v0.1" and went looking for hey_mycroft_v0.onnx. A
// version suffix is not a file extension.
func ModelStem(owwModel string) string {
	name := strings.TrimSpace(owwModel)
	if !strings.HasSuffix(name, ".onnx") {
		return name
	}
	return strings.TrimSuffix(filepath.Base(name), ".onnx")
}

// ExtraModel is one entry of owwExtraModels as the device was given it:
// Model is the controller's value (a stem, or a path for a custom model).
type ExtraModel struct {
	Model     string
	Threshold float32
	Personal  bool
}

// Open loads ONNX Runtime and the three models for owwModel, and starts a
// Scorer.
//
// A missing library or model returns an error and is NOT a failure of the
// device: shadow mode is off until someone installs them, the caller logs it
// once and carries on with controller-side wake word. That is the whole reason
// the runtime is dlopen'd rather than linked.
//
// extras (owwExtraModels, HV-63) are loaded on the same runtime and scored on
// the primary's embedding stream. An extra is only ever an addition: one that
// is missing, fails to load, repeats the primary or another extra, or has no
// usable threshold is logged, listed in Skipped, and left out. Nothing about
// an extra can fail Open or change how the primary scores.
func Open(owwModel string, threshold float32, extras []ExtraModel, onCross func(Crossing)) (*Scorer, error) {
	dir := Dir()
	stem := ModelStem(owwModel)
	if stem == "" {
		return nil, fmt.Errorf("shadow: no wake word model configured")
	}

	models := ort.Models{
		Melspec:    filepath.Join(dir, "melspectrogram.onnx"),
		Embedding:  filepath.Join(dir, "embedding_model.onnx"),
		Classifier: filepath.Join(dir, stem+".onnx"),
	}
	// Checked up front so the log names the missing file. ORT's own error for a
	// bad path mentions neither which of the three it was nor what was expected
	// there, and this is a path people will get wrong while installing by hand.
	for what, p := range map[string]string{
		"melspectrogram model": models.Melspec,
		"embedding model":      models.Embedding,
		"classifier model":     models.Classifier,
	} {
		if _, err := os.Stat(p); err != nil {
			return nil, fmt.Errorf("shadow: %s not installed at %s", what, p)
		}
	}

	// The streaming embedding is optional (#893): without the file, or with
	// one that fails its self-check, the stock model scores as before.
	if p := filepath.Join(dir, EmbeddingStreamFile); fileExists(p) {
		models.EmbeddingStream = p
	}

	lib := filepath.Join(dir, "libonnxruntime.so")
	rt, err := ort.Open(lib)
	if err != nil {
		return nil, fmt.Errorf("shadow: %w", err)
	}
	inf, err := rt.NewInferer(models, ort.DefaultOptions())
	if err != nil {
		return nil, fmt.Errorf("shadow: %w", err)
	}

	plan, skipped := PlanExtras(stem, extras, func(p string) bool { return fileExists(filepath.Join(dir, p)) })
	var loaded []Extra
	for _, e := range plan {
		cls, err := rt.NewClassifier(filepath.Join(dir, e.Model+".onnx"), ort.DefaultOptions())
		if err != nil {
			skipped = append(skipped, fmt.Sprintf("%s (load: %v)", e.Model, err))
			continue
		}
		e.Cls, e.Closer = cls, cls
		loaded = append(loaded, e)
	}
	for _, why := range skipped {
		log.Printf("[shadow] extra wake word skipped: %s", why)
	}

	s := NewMultiScorer(inf, threshold, stem, loaded, onCross)
	s.closer = inf
	s.skipped = skipped
	s.info = fmt.Sprintf("onnxruntime %s, model %s, xnnpack=%v, streaming embedding: %s",
		rt.Version(), stem, inf.XNNPACKActive(), inf.StreamStatus())
	if len(loaded) > 0 {
		names := make([]string, len(loaded))
		for i, e := range loaded {
			kind := ""
			if e.Personal {
				kind = " personal"
			}
			names[i] = fmt.Sprintf("%s@%.2f%s", e.Model, e.Threshold, kind)
		}
		s.info += ", extras: " + strings.Join(names, " ")
	}
	return s, nil
}

// PlanExtras decides which extras Open will try to load, without loading
// anything: the stem of each, deduplicated against the primary and each other,
// with a positive threshold and its file present (exists is given the file
// NAME, "<stem>.onnx"). Order is kept, and at most MaxExtras survive.
// skipped says why each other entry was left out, one line per entry.
func PlanExtras(primaryStem string, extras []ExtraModel, exists func(name string) bool) (plan []Extra, skipped []string) {
	seen := map[string]bool{primaryStem: true}
	for _, x := range extras {
		stem := ModelStem(x.Model)
		switch {
		case stem == "":
			skipped = append(skipped, "(no model named)")
		case seen[stem]:
			skipped = append(skipped, fmt.Sprintf("%s (already scored)", stem))
		case !(x.Threshold > 0 && x.Threshold <= 1):
			skipped = append(skipped, fmt.Sprintf("%s (threshold %v outside (0, 1])", stem, x.Threshold))
		case !exists(stem + ".onnx"):
			skipped = append(skipped, fmt.Sprintf("%s (not installed)", stem))
		case len(plan) >= MaxExtras:
			skipped = append(skipped, fmt.Sprintf("%s (more than %d extras)", stem, MaxExtras))
		default:
			seen[stem] = true
			plan = append(plan, Extra{Model: stem, Threshold: x.Threshold, Personal: x.Personal})
		}
	}
	return plan, skipped
}

// ExtrasSig identifies the extras as the scorer would be built for them now:
// the list itself (stem and kind, NOT threshold, which changes live) and each
// file's presence, size and modification time. The caller rebuilds the scorer
// when it changes, which is how an extra installed after the config arrived
// comes into use, and how one replaced on disk is reloaded.
func ExtrasSig(extras []ExtraModel) string {
	var b strings.Builder
	for _, x := range extras {
		stem := ModelStem(x.Model)
		fmt.Fprintf(&b, "%s/%v=", stem, x.Personal)
		if st, err := os.Stat(filepath.Join(Dir(), stem+".onnx")); err == nil && !st.IsDir() {
			fmt.Fprintf(&b, "%d@%d", st.Size(), st.ModTime().UnixNano())
		}
		b.WriteByte(';')
	}
	return b.String()
}

// Skipped lists the extras Open left out, and why. Fixed at construction.
func (s *Scorer) Skipped() []string { return s.skipped }

// EmbeddingStreamFile is the streaming embedding model's name in Dir(). It
// must match em_oww_assets.STREAM_EMBEDDING on the controller, which installs
// it.
const EmbeddingStreamFile = "embedding_stream.onnx"

// StreamFileSig identifies the streaming model file as it is now: empty when
// absent, otherwise its size and modification time. The caller rebuilds the
// scorer when this changes, which is how a model installed while the device
// is running comes into use without a restart. A file that fails its
// self-check keeps its signature, so it is tried once and not on every push.
func StreamFileSig() string {
	st, err := os.Stat(filepath.Join(Dir(), EmbeddingStreamFile))
	if err != nil || st.IsDir() {
		return ""
	}
	return fmt.Sprintf("%d@%d", st.Size(), st.ModTime().UnixNano())
}

func fileExists(p string) bool {
	st, err := os.Stat(p)
	return err == nil && !st.IsDir()
}
