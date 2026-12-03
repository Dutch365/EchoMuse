package listen

// ExtraWake is what a crossing from one of owwExtraModels may do (HV-63).
//
// Barge-in is the primary's alone: an extra crossing while a reply is still in
// the classifier's window (replyInWindow, VoiceAudible(ScoreSpan)) is not a
// wake at all, because cutting the reply happens on the device at once and a
// personal phrase must not act before the controller has checked who spoke.
// Music is not a reply, so a personal phrase over music is an ordinary wake.
//
// ring says whether the device lights the listening ring (and ducks music) at
// the crossing (#263). A personal phrase does not: its check takes up to 1.5s
// and rejects silently, so a ring at the crossing would flash on every
// rejected wake. The controller lights it after listen_ack instead.
//
// The primary is unchanged: always a wake (barge rules as before), ring at
// the crossing.
func ExtraWake(primary, personal, replyInWindow bool) (wake, ring bool) {
	if primary {
		return true, true
	}
	if replyInWindow {
		return false, false
	}
	return true, !personal
}
