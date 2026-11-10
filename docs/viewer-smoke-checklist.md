# Viewer smoke checklist (manual sign-off)

The server, its security rules and the API are covered by automated tests. The browser page itself is
checked by hand with this list, once per release and after any change to `app.js`, `style.css` or
`index.html`. Use a project that has pending records and at least one proposed supersession.

1. [ ] Run `acki view` from the project folder. The terminal prints a URL ending in `?t=...` and the browser opens.
2. [ ] The address bar shows `http://127.0.0.1:<port>/` **without** the token after the page loads.
3. [ ] Pasting the same URL without `?t=...` into a fresh private window shows an error, not the graph.
4. [ ] The graph is drawn. Pending records and relationships are **dashed**; decided ones are solid.
5. [ ] The legend explains dashed, supported, validated, rejected/superseded and the flagged marker.
6. [ ] The toolbar counts match `acki status` (`review backlog` and `pending relationships`).
7. [ ] Clicking a record fills the side panel with its text, masked quotes, connections and history.
8. [ ] **Approve** turns a dashed record solid and the pending count drops; the message appears in the panel.
9. [ ] **Edit** with plain text works; an edit containing a fake key (for example `sk-ant-api03-` followed by 40 letters) is refused with a message and the old text stays.
10. [ ] **Approve** on a validated record is disabled; **Reject** on it works.
11. [ ] Clicking a SUPERSEDES relationship shows the exact sentence "Confirming marks <older decision> as superseded"; **Confirm supersession** turns the older decision grey and removes it from the default view.
12. [ ] **Why chain**, **Supersession history** and **Affecting this component** highlight the expected items and dim the rest; **Clear highlight** restores the view.
13. [ ] Search finds a record by a word from its title and centres it.
14. [ ] The project dropdown switches to another project and back.
15. [ ] Text that looks like markup (a title such as `<img src=x onerror=alert(1)>`) is shown literally and nothing executes.
16. [ ] In the browser developer tools, the Network tab shows requests only to `127.0.0.1:<port>`, and the Console shows no Content-Security-Policy violations.
17. [ ] Pressing Ctrl+C in the terminal stops the server; reloading the page then fails.

Signed off by: ____________  Date: ____________  Version/commit: ____________
