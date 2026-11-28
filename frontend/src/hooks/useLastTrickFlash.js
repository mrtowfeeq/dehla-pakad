import { useEffect, useRef, useState } from "react";

// The finished trick to keep on the table for 1.5s after it completes, or null. The server state that
// completes a trick already has an empty current trick (its four cards are only in `last_trick`), so a view
// that drew only `trick` would never show the fourth card. Shared by the player table and the spectator view
// so both show every completed trick for the same time.
export function useLastTrickFlash(st) {
  const [flash, setFlash] = useState(null);
  const prev = useRef(st?.tricks_played);
  useEffect(() => {
    if (!st) return;
    if (prev.current !== undefined && st.tricks_played > prev.current && st.last_trick) {
      setFlash(st.last_trick);
      const t = setTimeout(() => setFlash(null), 1500);
      prev.current = st.tricks_played;
      return () => clearTimeout(t);
    }
    prev.current = st.tricks_played;
  }, [st?.tricks_played]); // eslint-disable-line react-hooks/exhaustive-deps
  // The state that completes a trick already has an empty current trick, and the effect above only sets
  // `flash` after that first render. Show the finished trick in that render too, so its cards never vanish
  // for a frame (which made them start leaving and then pop back in).
  const justCompleted = !!st && prev.current !== undefined && st.tricks_played > prev.current && !!st.last_trick;
  return flash || (justCompleted ? st.last_trick : null);
}
