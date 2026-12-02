# USCIS Tracker for macOS

**Read before installing.** Automatic case status polling requires a separately approved USCIS production Case Status API. The app has no authorized automatic access to the two internal myUSCIS JSON endpoints. Their data, including internal Event Codes and Silent Updates, is available to the app through manual import of account responses. Entering a receipt number only registers the case locally until you connect a data source.

A native SwiftUI app for locally tracking your own I-485, I-765, and I-131 case history. Unchanged snapshots update the UI with Python rules. On compatible Macs, changed snapshots can be analyzed with local Qwen. After a local report is ready, you can explicitly preview and send a redacted summary for an optional ChatGPT second opinion.

## One-click setup

1. On GitHub, choose **Code → Download ZIP**. Extract it and double-click **Install.command**.
2. On a fresh Mac, approve Apple's Command Line Tools prompt if it appears. The installer waits for it, saves the source at `~/uscis-tracker`, and installs and opens **USCIS Tracker.app** in `/Applications`. Accounts without write access use `~/Applications`. Existing source folders and case archives are preserved.
3. In **Overview**, click **添加案件…** and enter your receipt number. The app shows the next step based on your data source. Without an approved production API, click the case card’s **复制号码并打开 USCIS** to check in your browser. To save a local history and generate analysis, use **导入案件 JSON…** with a response you obtained from your account. Settings groups optional API, email, and model configuration under **显示高级设置**.

If Finder cannot run the downloaded script, open Terminal in the extracted directory and run:

```sh
/bin/zsh Install.command
```

The installer reuses a compatible Ollama and existing model files when available. On eligible Macs it fetches the official signed Ollama build and `qwen3.8:27b-mlx` when needed. The model is about 18 GB. Use `/bin/zsh Install.command --skip-model` to install the app without downloading the model. Running the installer again can complete an interrupted download. macOS may require confirmation before opening an app built with a local signature.

To upgrade an existing installation, quit the app, then update and rebuild from your checkout:

```sh
git -C ~/uscis-tracker pull --ff-only
/bin/zsh ~/uscis-tracker/Install.command --skip-model
```

| Requirements | Support |
| --- | --- |
| Native app, import, history, data comparison | macOS 15+, Apple Silicon or Intel |
| Local Qwen MLX | Apple Silicon, at least 32 GiB unified memory and approximately 24 GiB free for the download |
| Optional ChatGPT second opinion | A completed local report, a separate confirmation for each send, and an eligible ChatGPT account |
| USCIS and Gmail integrations | The account holder's own authorization and setup |

Intel Macs and lower-memory Macs retain the Python rules and UI. The MLX model is skipped on those machines. The installer requires no Homebrew, Python package installation, API keys, or administrator elevation. The one-time Apple toolchain prompt is possible when the tools are missing.

## Data and access

- Data lives in `~/Library/Application Support/USCIS Tracker/`. Configurations, JSON archives, databases, benchmarks, mail files, and credentials are excluded from the repository.
- Account-internal USCIS responses are accepted only through manual import. Automatic case status polling uses separately approved production API access. No browser session or password is collected.
- Optional ChatGPT review uses official OAuth and the signed-in user's plan. It sends only the previewed summary after a separate click. Local report text, exact timestamps, identities, and raw USCIS data are excluded.
- Case queries and local AI use separate macOS LaunchAgents. Closing the app does not stop the registered jobs. With a start time falling during sleep, launchd can run the task after wake.
- Read [the Chinese usage guide](USCIS-Tracker-Guide.md) for configuration, data paths, uninstall, and the synthetic model benchmark.

## Build and test

```sh
/bin/zsh Install.command --build-only ./build
/usr/bin/python3 -m unittest -v test_tracker test_chatgpt_review test_setup
```

The build includes a native JSON and public-key verification smoke test on the current architecture. Python tests use synthetic records. If you distribute a build directly, normal Apple code-signing and notarization requirements for that distribution apply.
