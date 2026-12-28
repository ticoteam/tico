import TicoCore
import WebKit

/// A web view with no page of its own, in one company's website data store, that loads the server's sign-out and
/// nothing after it: the session is deleted on the server and its cookie in the store the company's page uses, whether
/// that page is loaded or not. It lets go once the sign-out answered, failed, or 15 s passed.
@MainActor
final class SessionRevoker: NSObject, WKNavigationDelegate {
    private let origin: String
    private var webView: WKWebView?
    private var done: (() -> Void)?
    private var timeout: Task<Void, Never>?

    init(origin: String, store: WKWebsiteDataStore) {
        self.origin = origin
        super.init()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = store
        config.limitsNavigationsToAppBoundDomains = false
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        webView = view
    }

    func start(_ url: URL, done: @escaping () -> Void) {
        self.done = done
        webView?.load(URLRequest(url: url))
        timeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(NativeSignIn.verifyTimeout))
            guard !Task.isCancelled else { return }
            self?.finish()
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void)
    {
        let isMain = action.targetFrame?.isMainFrame ?? false
        if isMain, let raw = action.request.url?.absoluteString, NativeSignIn.revokeFollows(raw, origin: origin) {
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
        // The sign-out answered with where to go next: the session and its cookie are gone already.
        if isMain { finish() }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { finish() }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { finish() }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { finish() }

    func cancel() {
        finish()
    }

    private func finish() {
        timeout?.cancel()
        timeout = nil
        webView?.navigationDelegate = nil
        webView?.stopLoading()
        webView = nil
        let done = done
        self.done = nil
        done?()
    }
}
