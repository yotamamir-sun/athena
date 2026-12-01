# Items

An item is anything asked of the human, or promised to them: a decision, a request, a result to read, a promise, an
incident. HQ files each one with `athena item add` (`athena ask` is the same command). The dashboard shows it where its
next move says: **Needs you** when the move is the human's, **Ready for you** for a result, and In flight otherwise.
The items live in `needs-you.json` in the state dir. Nothing edits that file by hand.

## Every ask says what it needs

The rule: no row sits in Needs you or Ready for you without saying what the human must do.

- An item whose next move is the human's (`--next you`, the default for a `decision` or `result`) carries a need: one
  line, at most 200 characters, naming the action and where it is done.

  ```
  athena item add "Itay: rule name on session" --name "Itay" --kind request --next you \
    --need "Approved and green: click Auto-merge on #11978" --pr acme/platform#11978
  ```

- A `request`, `result`, `promise` or `incident` whose next move is `you` needs `--need`. A `decision` needs its options
  (`--option`) or `--need`. `athena item add` refuses one without, and so does `athena item edit` when the edit would
  leave the item breaking the rule (an edit of its next move, kind, need or options). Then nothing is written. An edit of
  only its body or why still goes through on an item filed before the rule, which `check-needs` keeps listing. An empty
  `--need ""` clears the need, which is allowed only once the move is someone else's.
- An `--fyi` item is filed already resolved, so it needs none.
- athena's own next-you items say theirs too: the Claude sign-in incident, and a request turned to the human when they
  closed its worker's window.

The dashboard shows the need as **Needed from you: ...** under the item's title, and as a **Needed from you** section at
the top of its full view (`/item/<id>`). When an item has no need of its own, the line comes from, in order:

1. its PR's state, when the item has `--pr` and the PR offers buttons: "Approved and green: click Auto-merge or Merge",
   "Ready to send: click Auto-merge or Review + post", "Checks failing: click Re-check", "Changes requested: open the PR";
2. a decision's options: "Your call: Yes or No";
3. a result whose next move is someone else's: "read it, then mark it Done";
4. otherwise, for an item filed before the rule: "not stated: athena never said what this needs from you".

`athena item check-needs` lists the open items that break the rule, each with the edit that fixes it, and exits 1 when
there are any.

## An item about a PR carries the PR's buttons

A PR athena follows has its own row, with buttons that fit whose move it is: Review + post (or Request reviewers),
Auto-merge, Merge, Re-check, Open PR (see the athena skill, "Buttons on a Needs you PR row"). An item filed with `--pr`
shows the same buttons (a decision too, beside its own options), on its row under its need line and in its full view's
Needed from you section, whatever its kind (request, result, decision, promise). They come from its Needs you or Awaiting
review row, or, for a PR whose row is elsewhere (In flight while its checks run or its worker is on it, or no row at all),
from what that row would offer. Beside them it carries the send buttons the PR's own state still lacks, whoever's move
the PR's state says it is: Review + post while it is not posted in #open-prs (where a channel is set), Request
reviewers once it is posted (or with no channel) while it needs a review and nobody is asked, and Auto-merge while it is
off where athena merges. A PR whose checks fail, with changes requested, a draft, already set to merge, or held by
athena's gate (its live worker has not reported DONE, or HQ's review has not passed at its head, whatever its
checks read: the move's `gated`) sends nothing.
Merge and Re-check stay as the PR's row offers them. A PR whose row the view holds back (stacked on an open PR, or
dismissed from Awaiting review) lends none. The item keeps its own Done and Snooze. Dismiss, Discuss and Reply stay
with the PR's row.

`athena item add` and `athena item edit` refuse a `--need` that names a PR button (Review + post, Request reviewers,
Auto-merge, Merge, Re-check) the item's row would not show, saying why: "--need names a button the dash does not show
for acme/web#20: no Auto-merge, as a human merges in acme/web". The PR's state is the dash's own (watch.json and the PRs
athena follows), so a PR athena does not follow offers none. A Merge that starts a sentence or follows a colon ("Merge it on
GitHub", "Approved: Merge it on GitHub") is the verb, not the button.

A click on one of them queues exactly what the PR's row would: an answer whose item is `pr:<owner/repo#n>`, with the
PR head for Auto-merge and Merge, so HQ handles it the same way. Once one is queued, the item's row says so ("auto-merge
sent"), and the button and the ones it holds back wait, as on the PR's row. A decision carries none: its options
are its answer.

## The rest

`athena item -h` lists the commands: `add`, `edit`, `body`, `done`, `snooze`, `show`, `queue`, `requests`, `check`,
`check-needs` and `ignore`. The athena skill (section 6) is HQ's guide to filing, naming, answering and resolving items.
