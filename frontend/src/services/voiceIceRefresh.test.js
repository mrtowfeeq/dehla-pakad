import {
  CREDENTIAL_RESTART_BUDGET, CREDENTIAL_WAIT_MS, ICE_REFRESH_AHEAD_MS, ICE_REFRESH_REQUEST_INTERVAL_MS,
  RESTART_BUDGET_WINDOW_MS, VoicePeerManager, turnCredentialExpiry,
} from "@/services/voiceService";

// TURN credential refresh. Replacement ICE servers (voice_ice_servers) reach every open peer connection through
// setConfiguration() and every later one through its constructor. Staleness is timed from the server's
// ice_expires_in on the device's monotonic clock (never Date.now()), a failed connection with a stale credential
// waits for a new one before its ICE restart, and credential-related restarts are capped per connection.

class MockPeerConnection {
  constructor(configuration) {
    this.configuration = { bundlePolicy: "max-bundle", rtcpMuxPolicy: "require", iceCandidatePoolSize: 0,
      certificates: [{ id: "cert" }], ...configuration };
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
    this.setConfiguration = jest.fn((next) => { this.configuration = { ...this.configuration, ...next }; });
  }
}

const STUN = { urls: ["stun:voice.test:3478"] };
// Server-time expiry inside the username (as the backend makes it); unrelated to the device clock.
const SERVER_NOW_S = 1_800_000_000;
const turn = (expiry, tag = "a") => ({ urls: ["turn:voice.test:3478?transport=udp"],
  username: `${expiry}:${tag}`, credential: `credential-${tag}` });
const servers = (expiry, tag) => [STUN, turn(expiry, tag)];

async function settle() {
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
}

function setup({ self = "a", peers = ["b"], expiresIn = 3600, iceServers = servers(SERVER_NOW_S + expiresIn, "v1") } = {}) {
  const clock = { t: 1_000_000 }; // monotonic milliseconds, independent of Date.now()
  const send = jest.fn(() => true);
  const voice = new VoicePeerManager({ send, PeerConnection: MockPeerConnection, now: () => clock.t });
  voice.start({ sessionId: "s1", selfPeerId: self, participants: peers.map((peer_id) => ({ peer_id })),
    iceServers, iceExpiresIn: iceServers.some((server) => server.username) ? expiresIn : undefined });
  return { voice, send, clock };
}

const refreshRequests = (send) => send.mock.calls.filter(([message]) => message.type === "voice_ice_refresh").length;
const restartOffers = (pc) => pc.createOffer.mock.calls.filter(([options]) => options?.iceRestart).length;

async function ready(peer) {
  await settle();
  peer.pc.signalingState = "stable"; // the initial offer/answer finished
}

async function fail(peer) {
  peer.pc.connectionState = "failed";
  peer.pc.onconnectionstatechange();
  await settle();
}

async function refresh(voice, clock, expiresIn = 3600, tag = `t${clock.t}`) {
  const accepted = voice.updateIceServers({ sessionId: "s1", iceServers: servers(SERVER_NOW_S + clock.t / 1000 + expiresIn, tag),
    iceExpiresIn: expiresIn });
  await settle();
  return accepted;
}

beforeEach(() => jest.useFakeTimers());
afterEach(() => {
  jest.useRealTimers();
  jest.restoreAllMocks();
});

describe("credential freshness uses the server's remaining lifetime, not the device clock", () => {
  test("reads the server-time expiry from the TURN REST username (used only to order credentials)", () => {
    expect(turnCredentialExpiry(servers(SERVER_NOW_S + 600))).toBe(SERVER_NOW_S + 600);
    expect(turnCredentialExpiry([STUN])).toBeNull();
    expect(turnCredentialExpiry([{ urls: ["turn:x"], username: "static-user", credential: "x" }])).toBeNull();
  });

  test("a browser clock far AHEAD of the server neither requests credentials nor defers restarts", async () => {
    jest.spyOn(Date, "now").mockReturnValue((SERVER_NOW_S + 86_400 * 3) * 1000); // three days ahead
    const { voice, send } = setup({ expiresIn: 3600 });
    const peer = voice.peers.get("b");
    await ready(peer);
    expect(voice.requestIceRefreshIfStale("test")).toBe(false);
    await fail(peer);
    expect(refreshRequests(send)).toBe(0);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1); // the normal one-time restart, not a deferral
    expect(peer.awaitingCredentialRestart).toBeFalsy();
  });

  test("a browser clock far BEHIND the server still asks for a credential when it is really about to expire", async () => {
    jest.spyOn(Date, "now").mockReturnValue((SERVER_NOW_S - 86_400 * 3) * 1000); // three days behind
    const { voice, send, clock } = setup({ expiresIn: 3600 });
    expect(voice.requestIceRefreshIfStale("test")).toBe(false);
    clock.t += 3600 * 1000 - ICE_REFRESH_AHEAD_MS + 1; // the last minute of the credential's lifetime
    expect(voice.requestIceRefreshIfStale("test")).toBe(true);
    expect(send).toHaveBeenLastCalledWith({ type: "voice_ice_refresh", session_id: "s1" });
  });

  test("requests are limited to one per 15 s and stop once a fresh credential arrives", async () => {
    const { voice, send, clock } = setup({ peers: [], expiresIn: 30 });
    expect(voice.requestIceRefreshIfStale("test")).toBe(true);
    clock.t += ICE_REFRESH_REQUEST_INTERVAL_MS - 1;
    expect(voice.requestIceRefreshIfStale("test")).toBe(false);
    clock.t += 1;
    expect(voice.requestIceRefreshIfStale("test")).toBe(true);
    await refresh(voice, clock, 3600);
    clock.t += ICE_REFRESH_REQUEST_INTERVAL_MS;
    expect(voice.requestIceRefreshIfStale("test")).toBe(false);
    expect(refreshRequests(send)).toBe(2);
  });

  test("a server without ice_expires_in keeps the previous behaviour (no client-side staleness)", async () => {
    const clock = { t: 0 };
    const send = jest.fn(() => true);
    const voice = new VoicePeerManager({ send, PeerConnection: MockPeerConnection, now: () => clock.t });
    voice.start({ sessionId: "s1", selfPeerId: "a", participants: [{ peer_id: "b" }], iceServers: servers(SERVER_NOW_S + 1) });
    const peer = voice.peers.get("b");
    await ready(peer);
    clock.t += 10 * 3600 * 1000;
    await fail(peer);
    expect(refreshRequests(send)).toBe(0);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
  });
});

describe("deferred ICE restart with a stale credential", () => {
  test("a failed connection with a stale credential waits for the new one, then restarts with it", async () => {
    const { voice, send, clock } = setup({ expiresIn: 30 }); // already within the last minute
    const peer = voice.peers.get("b");
    await ready(peer);
    await fail(peer);
    expect(refreshRequests(send)).toBe(1);
    expect(peer.pc.restartIce).not.toHaveBeenCalled();
    expect(restartOffers(peer.pc)).toBe(0);
    expect(peer.awaitingCredentialRestart).toBeTruthy();

    await refresh(voice, clock, 3600, "fresh");
    expect(peer.pc.setConfiguration).toHaveBeenCalledTimes(1);
    expect(peer.pc.configuration.iceServers[1].username).toMatch(/:fresh$/);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(restartOffers(peer.pc)).toBe(1);
    expect(peer.awaitingCredentialRestart).toBeNull();
  });

  test("a refresh arriving after the state moved to checking still performs the deferred restart", async () => {
    const { voice, clock } = setup({ expiresIn: 30 });
    const peer = voice.peers.get("b");
    await ready(peer);
    await fail(peer);
    peer.pc.connectionState = "connecting"; // ICE went back to checking on its own
    await refresh(voice, clock, 3600);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(restartOffers(peer.pc)).toBe(1);
  });

  test("a connection that recovered by itself while waiting is not restarted", async () => {
    const { voice, clock } = setup({ expiresIn: 30 });
    const peer = voice.peers.get("b");
    await ready(peer);
    await fail(peer);
    peer.pc.connectionState = "connected";
    await refresh(voice, clock, 3600);
    expect(peer.pc.restartIce).not.toHaveBeenCalled();
    expect(peer.awaitingCredentialRestart).toBeNull();
  });

  test("no credential: ask once more after 5 s, then restart with the current servers after another 5 s", async () => {
    const { voice, send } = setup({ expiresIn: 30 });
    const peer = voice.peers.get("b");
    await ready(peer);
    await fail(peer);
    expect(refreshRequests(send)).toBe(1);
    jest.advanceTimersByTime(CREDENTIAL_WAIT_MS - 1);
    expect(refreshRequests(send)).toBe(1);
    jest.advanceTimersByTime(1);
    expect(refreshRequests(send)).toBe(2); // the retry bypasses the 15 s client interval
    expect(peer.pc.restartIce).not.toHaveBeenCalled();
    jest.advanceTimersByTime(CREDENTIAL_WAIT_MS);
    await settle();
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1); // bounded fallback
    expect(restartOffers(peer.pc)).toBe(1);
    expect(peer.awaitingCredentialRestart).toBeNull();
    jest.advanceTimersByTime(10 * CREDENTIAL_WAIT_MS);
    expect(refreshRequests(send)).toBe(2); // no further timers or requests
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
  });

  test("network recovery with a stale credential waits for the new credential", async () => {
    const { voice, send, clock } = setup({ expiresIn: 30 });
    const peer = voice.peers.get("b");
    await ready(peer);
    peer.pc.connectionState = "disconnected";
    voice.restartOffererPeers();
    await settle();
    expect(refreshRequests(send)).toBe(1);
    expect(peer.pc.restartIce).not.toHaveBeenCalled();
    await refresh(voice, clock, 3600);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(restartOffers(peer.pc)).toBe(1);
  });

  test("network recovery with a fresh credential restarts at once, as before", async () => {
    const { voice, send } = setup({ expiresIn: 3600 });
    const peer = voice.peers.get("b");
    await ready(peer);
    peer.pc.connectionState = "failed";
    voice.restartOffererPeers();
    await settle();
    expect(refreshRequests(send)).toBe(0);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
  });

  test("only the offerer restarts; the answerer only asks for a credential", async () => {
    const { voice, send, clock } = setup({ self: "m", peers: ["a", "z"], expiresIn: 30 });
    const answererSide = voice.peers.get("a"); // "a" < "m": the other side offers
    const offererSide = voice.peers.get("z");
    await ready(answererSide);
    await ready(offererSide);
    await fail(answererSide);
    await fail(offererSide);
    expect(answererSide.awaitingCredentialRestart).toBeFalsy();
    expect(refreshRequests(send)).toBe(1); // one request covers both connections
    await refresh(voice, clock, 3600);
    expect(offererSide.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(answererSide.pc.restartIce).not.toHaveBeenCalled();
    expect(answererSide.pc.setConfiguration).toHaveBeenCalledTimes(1); // it still gets the new servers
    jest.advanceTimersByTime(4 * CREDENTIAL_WAIT_MS);
    expect(answererSide.pc.restartIce).not.toHaveBeenCalled();
  });

  test("leaving the call cancels a pending credential wait", async () => {
    const { voice, send } = setup({ expiresIn: 30 });
    const peer = voice.peers.get("b");
    await ready(peer);
    await fail(peer);
    voice.close();
    jest.advanceTimersByTime(4 * CREDENTIAL_WAIT_MS);
    expect(refreshRequests(send)).toBe(1);
    expect(peer.pc.restartIce).not.toHaveBeenCalled();
  });
});

describe("restart budget", () => {
  test("repeated failures never cause unlimited credential requests or ICE restarts, and the budget resets", async () => {
    const { voice, send, clock } = setup({ expiresIn: 30 });
    const peer = voice.peers.get("b");
    await ready(peer);
    // TURN unreachable: every restart fails again. Refreshes keep arriving (as from the server's pings).
    for (let round = 0; round < 6; round += 1) {
      await fail(peer);
      jest.advanceTimersByTime(2 * CREDENTIAL_WAIT_MS);
      await settle();
      clock.t += 20_000;
      await refresh(voice, clock, round % 2 ? 3600 : 30);
      peer.pc.signalingState = "stable";
    }
    expect(peer.pc.restartIce.mock.calls.length).toBeLessThanOrEqual(CREDENTIAL_RESTART_BUDGET);
    expect(restartOffers(peer.pc)).toBeLessThanOrEqual(CREDENTIAL_RESTART_BUDGET);
    expect(refreshRequests(send)).toBeLessThanOrEqual(8);

    // An hour later the budget is available again for genuine recovery.
    clock.t += RESTART_BUDGET_WINDOW_MS;
    const before = peer.pc.restartIce.mock.calls.length;
    peer.pc.connectionState = "failed";
    await refresh(voice, clock, 3600);
    expect(peer.pc.restartIce.mock.calls.length).toBe(before + 1);
  });

  test("a new peer connection starts with a full budget and the latest servers", async () => {
    const { voice, clock } = setup({ expiresIn: 3600 });
    await refresh(voice, clock, 3600, "latest");
    await voice.receive({ type: "voice_peer_joined", session_id: "s1", participant: { peer_id: "c" } });
    const peer = voice.peers.get("c");
    expect(peer.pc.configuration.iceServers[1].username).toMatch(/:latest$/);
    expect(peer.credentialRestarts || []).toEqual([]);
  });
});

describe("applying refreshed servers", () => {
  test("healthy connections only get setConfiguration: no restart, no new offer, same objects", async () => {
    const { voice, clock } = setup({ peers: ["b", "c"], expiresIn: 3600 });
    const b = voice.peers.get("b");
    const c = voice.peers.get("c");
    await ready(b);
    await ready(c);
    b.pc.connectionState = "connected";
    c.pc.connectionState = "connecting";
    const offers = [b.pc.createOffer.mock.calls.length, c.pc.createOffer.mock.calls.length];
    expect(await refresh(voice, clock, 3600)).toBe(true);
    for (const peer of [b, c]) {
      expect(peer.pc.setConfiguration).toHaveBeenCalledTimes(1);
      expect(peer.pc.restartIce).not.toHaveBeenCalled();
      expect(peer.pc.close).not.toHaveBeenCalled();
    }
    expect([b.pc.createOffer.mock.calls.length, c.pc.createOffer.mock.calls.length]).toEqual(offers);
    expect(voice.peers.get("b")).toBe(b);
  });

  test("setConfiguration gets the new servers plus the unchangeable fields, never certificates", async () => {
    const { voice, clock } = setup();
    const peer = voice.peers.get("b");
    await refresh(voice, clock, 3600, "n");
    const applied = peer.pc.setConfiguration.mock.calls[0][0];
    expect(Object.keys(applied).sort()).toEqual(["bundlePolicy", "iceCandidatePoolSize", "iceServers", "rtcpMuxPolicy"]);
    expect(applied.bundlePolicy).toBe("max-bundle");
    expect(applied.rtcpMuxPolicy).toBe("require");
    expect(applied).not.toHaveProperty("certificates");
    expect(applied.iceServers[1].username).toMatch(/:n$/);
  });

  test("a restart requested while negotiation is not stable runs once the state is stable again", async () => {
    const { voice, clock } = setup({ expiresIn: 3600 });
    const peer = voice.peers.get("b");
    await settle(); // the initial offer is out: have-local-offer
    expect(peer.pc.signalingState).toBe("have-local-offer");
    peer.pc.connectionState = "failed";
    await refresh(voice, clock, 3600);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(restartOffers(peer.pc)).toBe(0); // cannot offer yet
    peer.pc.signalingState = "stable"; // the answer arrived
    peer.pc.onsignalingstatechange();
    await settle();
    expect(restartOffers(peer.pc)).toBe(1);
  });

  test("duplicate, older, credential-less and other-session updates are ignored", async () => {
    const { voice } = setup({ expiresIn: 900, iceServers: servers(SERVER_NOW_S + 900, "current") });
    const pc = voice.peers.get("b").pc;
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: servers(SERVER_NOW_S + 900, "dup"), iceExpiresIn: 900 })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: servers(SERVER_NOW_S + 300, "old"), iceExpiresIn: 300 })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: [STUN] })).toBe(false);
    expect(voice.updateIceServers({ sessionId: "other", iceServers: servers(SERVER_NOW_S + 5000), iceExpiresIn: 5000 })).toBe(false);
    expect(pc.setConfiguration).not.toHaveBeenCalled();
  });

  test("a browser that rejects or lacks setConfiguration keeps its connections", async () => {
    const { voice, clock } = setup({ peers: ["b", "c", "d"] });
    voice.peers.get("b").pc.setConfiguration.mockImplementation(() => { throw new DOMException("x", "InvalidModificationError"); });
    voice.peers.get("c").pc.setConfiguration = undefined;
    expect(await refresh(voice, clock, 3600)).toBe(true);
    expect(voice.peers.get("d").pc.setConfiguration).toHaveBeenCalledTimes(1);
    expect(voice.peers.size).toBe(3);
  });

  test("after a reconnect, updates for the previous voice session are ignored", async () => {
    const { voice } = setup();
    voice.close();
    voice.start({ sessionId: "s2", selfPeerId: "a", participants: [{ peer_id: "b" }],
      iceServers: servers(SERVER_NOW_S + 3600, "n"), iceExpiresIn: 3600 });
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: servers(SERVER_NOW_S + 7200), iceExpiresIn: 7200 })).toBe(false);
    expect(voice.peers.get("b").pc.setConfiguration).not.toHaveBeenCalled();
  });
});

describe("TURN disabled", () => {
  test("STUN-only sessions behave as before: immediate one-time restart, no requests, no updates", async () => {
    const { voice, send, clock } = setup({ iceServers: [STUN] });
    const peer = voice.peers.get("b");
    await ready(peer);
    clock.t += 10 * 3600 * 1000;
    await fail(peer);
    expect(peer.pc.restartIce).toHaveBeenCalledTimes(1);
    expect(peer.awaitingCredentialRestart).toBeFalsy();
    voice.restartOffererPeers();
    jest.advanceTimersByTime(4 * CREDENTIAL_WAIT_MS);
    expect(refreshRequests(send)).toBe(0);
    expect(voice.updateIceServers({ sessionId: "s1", iceServers: [STUN] })).toBe(false);
    expect(peer.pc.setConfiguration).not.toHaveBeenCalled();
  });
});
