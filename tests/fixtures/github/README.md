# Recorded GitHub repository metadata

`readboard.json` holds what `kibitz profile draft` read from the public repository `qiyi71w/readboard` (default branch at the recorded `commit`) through the kibitzbot App: the repository's fork parent, languages, labels with descriptions, and the file list of the default branch. Only the files the command reads have content (the GitHub Actions workflows and issue templates); every other path is kept with empty content so manifest and guide detection see the real file list. No credentials or tokens are recorded.

`tests/test_onboarding.py` loads it into `kibitzbot.testing.fake_github.FakeGitHub` (as an installed private repository or as an uninstalled public one).
