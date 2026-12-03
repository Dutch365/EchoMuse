package listen

import "testing"

func TestExtraWake(t *testing.T) {
	cases := []struct {
		name                     string
		primary, personal, reply bool
		wake, ring               bool
	}{
		{"primary", true, false, false, true, true},
		{"primary over a reply is a barge, as before", true, false, true, true, true},
		{"personal: a wake, no ring until the ack", false, true, false, true, false},
		{"personal over a reply: never a barge", false, true, true, false, false},
		{"non-personal extra: a wake with the ring", false, false, false, true, true},
		{"non-personal extra over a reply: barge is the primary's", false, false, true, false, false},
	}
	for _, c := range cases {
		wake, ring := ExtraWake(c.primary, c.personal, c.reply)
		if wake != c.wake || ring != c.ring {
			t.Errorf("%s: got wake=%v ring=%v, want wake=%v ring=%v", c.name, wake, ring, c.wake, c.ring)
		}
	}
}
