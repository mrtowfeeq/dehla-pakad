import {
  ICE_REFRESH_AHEAD_MS, ICE_REFRESH_REQUEST_INTERVAL_MS, VoicePeerManager, turnCredentialExpiry,
} from "@/services/voiceService";

// TURN credential refresh: replacement ICE servers from the server (voice_ice_servers) reach every open peer
// connection through setConfiguration() and every later one through its constructor, without restarting
// healthy connections.

class MockPeerConnection {
  constructor(configuration) {
    this.configuration = { bundlePolicy: "max-bundle", ...configuration };
    this.signalingState = "stable";
    this.connectionState = "new";
    this.iceConnectionState = "new";
    this.iceGatheringState = "new";
    this.transceivers = [];
    const makeTransceiver = (direction, mid = null) => {
      const transceiver = { mid, direction, stopped: false, receiver: { track: { kind: "audio" } },
        sender: { track: null, replaceTrack: jest.fn(async (track) => { transceiver.sender.track = track; }) } };
      this.transceivers.push(transceiver);
      return transceiver;
    };
    this.addTransceiver = jest.fn((kind, init) => makeTransceiver(init?.direction || "sendrecv"));
    this.getTransceivers = jest.fn(() => [...this.transceivers]);
    this.createOffer = jest.fn(async (options) => ({ type: "offer", sdp: options?.iceRestart ? "restart-sdp" : "offer-sdp" }));
    this.createAnswer = jest.fn(async () => ({ type: "answer", sdp: "answer-sdp" }));
    this.setLocalDescription = jest.fn(async (description) => {
      this.localDescription = description;
      this.signalingState = description.type === "offer" ? "have-local-offer" : "stable";
    });
    this.setRemoteDescription = jest.fn(async (description) => {
      this.remoteDescription = description;
      this.signalingState = description.type === "offer" ? "have-remote-offer" : "stable";
    });
    this.addIceCandidate = jest.fn(async () => {});
    this.getSenders = jest.fn(() => this.transceivers.map((transceiver) => transceiver.sender));
    this.getStats = jest.fn(async () => new Map());
    this.restartIce = jest.fn();
    this.close = jest.fn(() => { this.connectionState = "closed"; });
    this.getConfiguration = jest.fn(() => ({ ...this.configuration }));
    this.setConfiguration = jest.fn((next) => { this.configuration = next; });
  }
}

const STUN = { urls: ["stun:voice.test:3478"] };
const turn = (expiry, tag = "a") => ({ urls: ["turn:voice.test:3478?transport=udp"],
  username: `${expiry}:${tag}`, credential: `credential-${tag}` });
const NOW_S = 1_800_000_000;
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function manager({ now = () => NOW_S * 1000, send = jest.fn(() => true) } = {}) {
  return { send, manager: new VoicePeerManager({ send, PeerConnection: MockPeerConnection, now }) };
}

async function answerOffer(peer) {
  // Completes the initial negotiation so the connection is "stable" again, as after a real answer.
  peer.pc.signalingState = "stable";
}

describe("TURN credential refresh", () => {
  test("reads the credential expiry from the TURN REST username and ignores STUN-only servers", () => {
    expect(turnCredentialExpiry([STUN, turn(NOW_S + 600)])).toBe(NOW_S + 600);
    expect(turnCredentialExpiry([STUN])).toBeNull();
    expect(turnCredentialExpiry([{ urls: ["turn:x"], username: "static-user", credential: "x" }])).toBeNull();
    expect(turnCredentialExpiry(null)).toBeNull();
  });

  test("open connections get the new servers via setConfiguration without restarting healthy calls", async () => {
    const { manager: voice } = manager();
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [{ peer_id: "b" }, { peer_id: "c" }],
      iceServers: [STUN, turn(NOW_S + 600, "old")] });
    await flush();
    const b = voice.peers.get("b");
    const c = voice.peers.get("c");
    await answerOffer(b);
    await answerOffer(c);
    b.pc.connectionState = "connected";
    c.pc.connectionState = "connecting";
    const offersBefore = [b.pc.createOffer.mock.calls.length, c.pc.createOffer.mock.calls.length];

    const fresh = [STUN, turn(NOW_S + 1200, "new")];
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: fresh })).toBe(true);
    await flush();

    for (const peer of [b, c]) {
      expect(peer.pc.setConfiguration).toHaveBeenCalledTimes(1);
      const applied = peer.pc.setConfiguration.mock.calls[0][0];
      expect(applied.iceServers).toBe(fresh);
      expect(applied.bundlePolicy).toBe("max-bundle"); // the rest of the configuration is kept
      expect(peer.pc.restartIce).not.toHaveBeenCalled();
      expect(peer.pc.close).not.toHaveBeenCalled();
    }
    expect([b.pc.createOffer.mock.calls.length, c.pc.createOffer.mock.calls.length]).toEqual(offersBefore);
    expect(voice.peers.get("b")).toBe(b); // the same connection objects, not recreated
    expect(voice.iceExpiresAt).toBe(NOW_S + 1200);
  });

  test("connections created after a refresh start with the latest servers", async () => {
    const { manager: voice } = manager();
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [], iceServers: [STUN, turn(NOW_S + 600, "old")] });
    const fresh = [STUN, turn(NOW_S + 1200, "new")];
    voice.updateIceServers({ sessionId: "s1", iceServers: fresh });
    await voice.receive({ type: "voice_peer_joined", session_id: "s1", participant: { peer_id: "z" } });
    expect(voice.peers.get("z").pc.configuration.iceServers).toBe(fresh);
  });

  test("duplicate, older, credential-less and other-session updates are ignored", async () => {
    const { manager: voice } = manager();
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [{ peer_id: "b" }],
      iceServers: [STUN, turn(NOW_S + 900, "current")] });
    await flush();
    const pc = voice.peers.get("b").pc;
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: [STUN, turn(NOW_S + 900, "dup")] })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: [STUN, turn(NOW_S + 300, "stale")] })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: [STUN] })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "old-session", iceServers: [STUN, turn(NOW_S + 2000)] })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: "nope" })).toBe(false);
    expect(pc.setConfiguration).not.toHaveBeenCalled();
    expect(voice.iceExpiresAt).toBe(NOW_S + 900);
  });

  test("a failed connection is ICE-restarted once per new credential, only by the offerer", async () => {
    const { manager: voice, send } = manager();
    voice.start({ sessionId: "s1", selfPeerId: "m", participants: [{ peer_id: "z" }, { peer_id: "a" }],
      iceServers: [STUN, turn(NOW_S + 600, "old")] });
    await flush();
    const offererSide = voice.peers.get("z"); // "m" < "z": this side offers
    const answererSide = voice.peers.get("a"); // "a" < "m": the other side offers
    await answerOffer(offererSide);
    offererSide.pc.connectionState = "failed";
    answererSide.pc.connectionState = "failed";

    voice.updateIceServers({ sessionId: "s1", iceServers: [STUN, turn(NOW_S + 1200, "v2")] });
    await flush();
    expect(offererSide.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(offererSide.pc.createOffer).toHaveBeenLastCalledWith({ iceRestart: true });
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ type: "voice_offer", to_peer_id: "z" }));
    expect(answererSide.pc.restartIce).not.toHaveBeenCalled();
    expect(answererSide.pc.setConfiguration).toHaveBeenCalledTimes(1); // still gets the new servers

    voice.updateIceServers({ sessionId: "s1", iceServers: [STUN, turn(NOW_S + 1200, "v2-again")] });
    await flush();
    expect(offererSide.pc.restartIce).toHaveBeenCalledTimes(1); // duplicate: no second restart

    await answerOffer(offererSide);
    voice.updateIceServers({ sessionId: "s1", iceServers: [STUN, turn(NOW_S + 1800, "v3")] });
    await flush();
    expect(offererSide.pc.restartIce).toHaveBeenCalledTimes(2); // still failed, new credential: one more try
  });

  test("a browser that rejects or lacks setConfiguration keeps its connections and other peers still update", async () => {
    const { manager: voice } = manager();
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [{ peer_id: "b" }, { peer_id: "c" }, { peer_id: "d" }],
      iceServers: [STUN, turn(NOW_S + 600)] });
    await flush();
    voice.peers.get("b").pc.setConfiguration.mockImplementation(() => { throw new DOMException("x", "InvalidModificationError"); });
    voice.peers.get("c").pc.setConfiguration = undefined;
    expect(() => voice.updateIceServers({ sessionId: "s1", iceServers: [STUN, turn(NOW_S + 1200, "n")] })).not.toThrow();
    expect(voice.peers.get("d").pc.setConfiguration).toHaveBeenCalledTimes(1);
    expect(voice.peers.size).toBe(3);
    expect(voice.peers.get("b").pc.close).not.toHaveBeenCalled();
  });

  test("asks for a new credential only when it expires soon, at most every 15 s, and never without TURN", async () => {
    let now = NOW_S * 1000;
    const { manager: voice, send } = manager({ now: () => now });
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [], iceServers: [STUN, turn(NOW_S + 600)] });
    const refreshes = () => send.mock.calls.filter(([message]) => message.type === "voice_ice_refresh");

    expect(voice.requestIceRefreshIfStale("test")).toBe(false); // ten minutes left
    now = (NOW_S + 600) * 1000 - ICE_REFRESH_AHEAD_MS + 1; // within the last minute
    expect(voice.requestIceRefreshIfStale("test")).toBe(true);
    expect(refreshes()).toEqual([[{ type: "voice_ice_refresh", session_id: "s1" }]]);
    now += ICE_REFRESH_REQUEST_INTERVAL_MS - 1;
    expect(voice.requestIceRefreshIfStale("test")).toBe(false);
    now += 1;
    expect(voice.requestIceRefreshIfStale("test")).toBe(true); // also after expiry, e.g. a tab that slept
    expect(refreshes()).toHaveLength(2);

    const { manager: stunOnly, send: stunSend } = manager({ now: () => (NOW_S + 10_000) * 1000 });
    stunOnly.start({ sessionId: "s2", selfPeerId: "a", participants: [], iceServers: [STUN] });
    expect(stunOnly.requestIceRefreshIfStale("test")).toBe(false);
    expect(stunSend).not.toHaveBeenCalledWith(expect.objectContaining({ type: "voice_ice_refresh" }));
  });

  test("a new peer connection with a stale credential is created at once and asks for a refresh", async () => {
    const now = (NOW_S + 590) * 1000; // 10 s before expiry
    const { manager: voice, send } = manager({ now: () => now });
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [], iceServers: [STUN, turn(NOW_S + 600)] });
    await voice.receive({ type: "voice_peer_joined", session_id: "s1", participant: { peer_id: "b" } });
    expect(voice.peers.has("b")).toBe(true);
    expect(send).toHaveBeenCalledWith({ type: "voice_ice_refresh", session_id: "s1" });
  });

  test("TURN disabled: STUN-only sessions never request or apply credential updates", async () => {
    const { manager: voice, send } = manager({ now: () => (NOW_S + 99_999) * 1000 });
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [{ peer_id: "b" }], iceServers: [STUN] });
    await flush();
    voice.restartOffererPeers();
    expect(voice.iceExpiresAt).toBeNull();
    expect(send).not.toHaveBeenCalledWith(expect.objectContaining({ type: "voice_ice_refresh" }));
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: [STUN] })).toBe(false);
    expect(voice.peers.get("b").pc.setConfiguration).not.toHaveBeenCalled();
  });

  test("after a reconnect, updates for the previous voice session are ignored", async () => {
    const { manager: voice } = manager();
    voice.start({ sessionId: "old", selfPeerId: "a", participants: [], iceServers: [STUN, turn(NOW_S + 600, "o")] });
    voice.close();
    expect(voice.updateIceServers({ sessionId: "old", iceServers: [STUN, turn(NOW_S + 1200)] })).toBe(false);
    voice.start({ sessionId: "new", selfPeerId: "a", participants: [{ peer_id: "b" }], iceServers: [STUN, turn(NOW_S + 3600, "n")] });
    await flush();
    expect(voice.updateIceServers({ sessionId: "old", iceServers: [STUN, turn(NOW_S + 7200)] })).toBe(false);
    expect(voice.peers.get("b").pc.setConfiguration).not.toHaveBeenCalled();
    expect(voice.iceExpiresAt).toBe(NOW_S + 3600);
  });
});
