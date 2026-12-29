import AppIntents
import TicoCore

/// Opens one company. Added to the Home Screen from Shortcuts, it is a 1×1 icon per company; Siri and Spotlight run
/// it too. It goes through the same router as a widget or a link.
struct OpenCompanyIntent: AppIntent {
    static let title: LocalizedStringResource = "Open Company"
    static let description = IntentDescription("Opens a company in Tico.")
    static let openAppWhenRun = true

    @Parameter(title: "Company")
    var company: CompanyEntity

    init() {}

    init(company: CompanyEntity) {
        self.company = company
    }

    static var parameterSummary: some ParameterSummary {
        Summary("Open \(\.$company)")
    }

    @MainActor
    func perform() async throws -> some IntentResult {
        AppModel.shared.router.openCompany(company.id)
        return .result()
    }
}

struct TicoShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: OpenCompanyIntent(),
            phrases: ["Open \(\.$company) in \(.applicationName)", "Open \(.applicationName)"],
            shortTitle: "Open Company",
            systemImageName: "building.2"
        )
    }
}
