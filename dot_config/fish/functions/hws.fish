function hws --description "Herdr workspace with claude, hunk, and shell tabs"
    if test "$HERDR_ENV" != 1
        echo "hws: not inside herdr" >&2
        return 1
    end
    set -l dir (path resolve (if set -q argv[1]; echo $argv[1]; else; pwd; end))
    if not test -d "$dir"
        echo "hws: $dir: not a directory" >&2
        return 1
    end

    # Take over the current workspace only while it holds nothing but this tab, so tabs
    # for different directories never mix in one workspace
    if not set -q argv[1]
        and test (herdr tab list --workspace $HERDR_WORKSPACE_ID | jq '.result.tabs | length') -eq 1
        herdr tab rename $HERDR_TAB_ID claude >/dev/null; or return
        __hws_side_tabs $HERDR_WORKSPACE_ID $dir; or return
        claude
    else
        # Without --label, herdr keeps renaming the workspace after its pane's cwd
        set -l created (herdr workspace create --cwd $dir --focus); or return
        set -l workspace (echo $created | jq -r .result.workspace.workspace_id)
        herdr tab rename (echo $created | jq -r .result.tab.tab_id) claude >/dev/null; or return
        herdr pane run (echo $created | jq -r .result.root_pane.pane_id) claude >/dev/null; or return
        __hws_side_tabs $workspace $dir
    end
end

function __hws_side_tabs --argument-names workspace dir
    # A repository already watched by a hunk session elsewhere does not need a second one
    if set -l root (git -C $dir rev-parse --show-toplevel 2>/dev/null)
        and not hunk session list --json | jq -e --arg root $root 'any(.sessions[]; .repoRoot == $root)' >/dev/null
        set -l base HEAD
        if git -C $dir rev-parse '@{u}' >/dev/null 2>&1
            set base '@{u}'
        end
        set -l pane (herdr tab create --workspace $workspace --cwd $dir --label hunk --no-focus | jq -r .result.root_pane.pane_id); or return
        # Quote the revision so the fish shell in the pane does not brace-expand @{u}
        herdr pane run $pane "hunk diff '$base' --watch" >/dev/null; or return
    end

    herdr tab create --workspace $workspace --cwd $dir --label shell --no-focus >/dev/null
end
