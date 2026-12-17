DASHBOARD LAYOUT (ALL FILES CHANGED FOR IT) AND THE RATINGS TEXT FIX

FILES IN THIS BUNDLE
  site/layout-shell.js                  NEW. Tabs on the left, filters on the right (sticky), visualizations in the middle
                                        (the only part that scrolls). Tables fit their content.
  site/am.js                            CHANGED. The loader also loads layout-shell.js (last in the list).
  sync_ratings.py                       CHANGED. Customer text (review, comments, item, category) is repaired from the
                                        encoding fault: 'ðŸŽ‰' becomes the emoji. Other text is left as it is.
  tests/test_layout_shell.js            15 checks in a real DOM (jsdom).
  tests/test_sync_ratings_text.py       4 checks: the repair, unchanged text, Google and Swiggy rows.
  package.json                          jsdom, for the layout test.

DEPLOY
  1. Copy site/layout-shell.js into the site folder, and replace site/am.js.
  2. Replace sync_ratings.py in the repo root. The next run of the dashboard update writes the repaired text.

BEFORE YOU DEPLOY THE LAYOUT
  The current Index_4da4ae.html also loads layout.js and layout.css, which were not in the upload. Their rules were not
  checked against layout-shell.js. Send layout.js and layout.css to confirm they do not conflict (for example, two layouts
  moving the same elements). If they do, one of them should be removed.

TESTS (from the repo root)
  npm install
  NODE_PATH=... node tests/test_layout_shell.js     15 checks
  python3 tests/test_sync_ratings_text.py           4 checks

NOT IN THIS BUNDLE
  Earlier changes from other sessions (city tables, KPT and O2D history, Daily and Product Level modules) are in their own zips.
