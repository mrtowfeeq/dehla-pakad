const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

/**
 * The voice channel's division exactly as the server computed it (VoiceService.capacity_for_game):
 * a place for every seated player (bots excepted), the administrator places, and spectators share the rest,
 * never more than `total` in all. Nothing is recalculated here, so the page always agrees with the server.
 */
export function voiceCapacityText(capacity) {
  if (!capacity || !Number.isFinite(capacity.total)) return "";
  return `${plural(capacity.total, "voice place")}: ${plural(capacity.player_places, "player")} · `
    + `${plural(capacity.spectator_places, "spectator")} · ${plural(capacity.admin_places, "administrator")}`;
}
