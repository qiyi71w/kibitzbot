"""Local issue index: every issue and pull request of each indexed repository, with the
history needed to show it as it stood at a cutoff time.

- ``records``: stored records and ``reconstruct`` (an item at a cutoff);
- ``store``: SQLite storage in the state database;
- ``sync``: fetching from GitHub, webhook refreshes and reconciliation (``IndexSync``);
- ``search``: text ranking over reconstructed items;
- ``query``: cutoff views, the MCP tools ``search_issues`` / ``fetch_issue_thread`` and
  the Classification prompt's duplicate candidates (``IssueIndex``).
"""
