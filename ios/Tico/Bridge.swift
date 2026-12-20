import TicoCore
import UIKit
import WebKit

/// `window.tico` on iOS (desktop/src/bridge.d.ts, without the desktop's `app` and `callWindow`). It is installed only
/// for a server whose `/healthz` asks for it (`native_bridge >= 1`), in the main frame only, and only while the page
/// is on the company's canonical origin. Every message is checked again here: the registered web view, the main
/// frame, the canonical (scheme, host, port) and the current document generation. Native-to-web events go through
/// `callAsyncJavaScript` with typed arguments, never built-up script text.
@MainActor
final class Bridge: NSObject, WKScriptMessageHandlerWithReply {
    static let handlerName = "tico"

    weak var session: CompanySession?

    init(session: CompanySession) {
        self.session = session
    }

    /// Adds the script and the handler to a new web view's configuration. The session keeps the returned bridge; the
    /// content controller holds it only weakly, so a closed page lets both go.
    static func install(on controller: WKUserContentController, session: CompanySession, origin: String) -> Bridge {
        let bridge = Bridge(session: session)
        let script = WKUserScript(source: source(origin: origin), injectionTime: .atDocumentStart, forMainFrameOnly: true, in: .page)
        controller.addUserScript(script)
        controller.addScriptMessageHandler(WeakReplyHandler(bridge), contentWorld: .page, name: handlerName)
        return bridge
    }

    static func source(origin: String) -> String {
        let own = jsonString(origin)
        let version = jsonString(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0")
        return bridgeScript.replacingOccurrences(of: "__OWN__", with: own).replacingOccurrences(of: "__VERSION__", with: version)
    }

    static func jsonString(_ s: String) -> String {
        let data = (try? JSONSerialization.data(withJSONObject: [s], options: [.fragmentsAllowed])) ?? Data("[\"\"]".utf8)
        return String(String(decoding: data, as: UTF8.self).dropFirst().dropLast())
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping @MainActor @Sendable (Any?, String?) -> Void)
    {
        guard let session, !session.bridgeRevoked, let webView = session.webView, message.webView === webView else {
            replyHandler(nil, "Refused: sender")
            return
        }
        let frame = message.frameInfo
        let sender = frame.securityOrigin
        guard BridgeArgs.senderAllowed(scheme: sender.protocol, host: sender.host, port: sender.port, isMainFrame: frame.isMainFrame,
                                       origin: session.origin),
            BridgeArgs.onOwnOrigin(webView.url?.absoluteString, origin: session.origin),
            let body = message.body as? [String: Any], let op = body["op"] as? String
        else {
            replyHandler(nil, "Refused: sender")
            return
        }
        let gen = (body["gen"] as? NSNumber)?.intValue ?? -1
        if op == "hello" {
            replyHandler(session.newDocument(), nil)
            return
        }
        // A message from an older document (before a reload or a navigation) is dropped.
        guard gen == session.docGen, session.bridgeReady else {
            replyHandler(nil, "Refused: stale document")
            return
        }
        let args = body["args"].flatMap { $0 is NSNull ? nil : $0 }
        Task { @MainActor in
            do {
                // The server may withdraw the bridge while a message waits its turn.
                guard !session.bridgeRevoked, gen == session.docGen else { throw BadArgument("stale document") }
                let result = try await AppModel.shared.handleBridge(op: op, args: args, from: session)
                replyHandler(result ?? NSNull(), nil)
            } catch let error as BadArgument {
                replyHandler(nil, error.description)
            } catch {
                replyHandler(nil, error.localizedDescription)
            }
        }
    }
}

/// WKUserContentController keeps its handlers strongly; this keeps the bridge (and so its session) from living on.
private final class WeakReplyHandler: NSObject, WKScriptMessageHandlerWithReply {
    weak var target: (NSObject & WKScriptMessageHandlerWithReply)?

    init(_ target: NSObject & WKScriptMessageHandlerWithReply) {
        self.target = target
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping @MainActor @Sendable (Any?, String?) -> Void)
    {
        guard let target else {
            replyHandler(nil, "Refused: gone")
            return
        }
        target.userContentController(controller, didReceive: message, replyHandler: replyHandler)
    }
}

/// web/src/desktop HapticKind, as the system's own feedback.
enum Haptics {
    static func play(_ kind: HapticKind) {
        switch kind {
        case .light: UIImpactFeedbackGenerator(style: .light).impactOccurred()
        case .medium: UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        case .selection: UISelectionFeedbackGenerator().selectionChanged()
        case .success: UINotificationFeedbackGenerator().notificationOccurred(.success)
        case .error: UINotificationFeedbackGenerator().notificationOccurred(.error)
        }
    }
}

/// The page side. Each document says hello once and gets its generation; every later message carries it, and every
/// event from the app is dropped unless it names this document's generation.
private let bridgeScript = #"""
(() => {
  'use strict';
  const OWN = __OWN__;
  if (window.top !== window || window.location.origin !== OWN) return;
  const handler = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.tico;
  if (!handler || window.tico) return;
  // [data-desktop="ios"] styles apply from the first paint, not once the app's scripts run (markDesktop). At document
  // start the root element may not exist yet: it is marked the moment the parser adds it.
  const mark = () => { document.documentElement.dataset.desktop = 'ios'; };
  if (document.documentElement) mark();
  else new MutationObserver((_, seen) => {
    if (!document.documentElement) return;
    seen.disconnect();
    mark();
  }).observe(document, { childList: true });
  const post = handler.postMessage.bind(handler);
  let gen = -1;
  let ready = null;
  const hello = () => (ready = post({ op: 'hello', gen: -1 }).then((g) => { gen = g; return g; }));
  hello();
  window.addEventListener('pageshow', (e) => { if (e.persisted) hello(); });
  const call = (op, args) => ready.then((g) => post({ op, args: args === undefined ? null : args, gen: g }));
  const send = (op, args) => { call(op, args).catch(() => {}); };
  const listeners = { companies: new Set(), calls: new Set() };
  const listen = (channel) => (cb) => {
    listeners[channel].add(cb);
    return () => { listeners[channel].delete(cb); };
  };
  Object.defineProperty(window, '__ticoReceive', {
    value: (channel, payload, g) => {
      if (g !== gen) return;
      if (channel === 'wake') { window.dispatchEvent(new Event('tico:wake')); return; }
      if (!listeners[channel]) return;
      for (const cb of [...listeners[channel]]) {
        try { cb(payload); } catch (e) { console.error(e); }
      }
    },
    writable: false, configurable: false, enumerable: false,
  });
  const none = () => undefined;
  const freeze = (o) => { Object.values(o).forEach((v) => { if (v && typeof v === 'object') freeze(v); }); return Object.freeze(o); };
  const tico = freeze({
    version: __VERSION__,
    platform: 'ios',
    companies: {
      list: () => call('companies.list'),
      switchTo: (id, url) => call('companies.switchTo', url === undefined ? { id } : { id, url }).then(none),
      add: (server) => call('companies.add', server === undefined ? {} : { server }).then(none),
      remove: (id) => call('companies.remove', { id }).then(none),
      reportSelf: (info) => send('companies.reportSelf', info),
      onChange: listen('companies'),
    },
    setBadge: (needs) => send('setBadge', needs),
    reportCall: (live) => send('reportCall', live),
    signingOut: () => call('signingOut').then(none),
    setFilesOrigin: (origin) => send('setFilesOrigin', origin),
    calls: {
      liveMicrophone: (on) => call('calls.liveMicrophone', on),
      join: (a) => call('calls.join', a).then(none),
      leave: () => call('calls.leave').then(none),
      setMuted: (on) => call('calls.setMuted', on).then(none),
      showRoutes: () => send('calls.showRoutes'),
      showScreen: () => send('calls.showScreen'),
      watchLevels: (on) => send('calls.watchLevels', on),
      current: () => call('calls.current'),
      onState: listen('calls'),
    },
    haptic: (kind) => send('haptic', kind),
  });
  Object.defineProperty(window, 'tico', { value: tico, writable: false, configurable: false, enumerable: true });
})();
"""#
