"""AgentX Phase 1 startup status."""

from config import load_settings


def main() -> None:
    settings = load_settings()
    print("AgentX initialized successfully (Phase 1).")
    print("Credential configuration:")
    for name, configured in settings.credential_status().items():
        print(f"  {name}: {'configured' if configured else 'not configured'}")


if __name__ == "__main__":
    main()
