---
name: find-next-work
description: ローカルのリポジトリから未commit、未push、stash、TODO、GitHub Actionsの最新の実行の失敗を集め、TODOの待ち条件が満たされたかを確かめ、マシンの状態(再起動待ち、パッケージの更新、失敗したユニット、miseの問題、ディスクの容量)も調べて、次に取りかかれる作業を報告する(fetch以外でリポジトリを変更せず、マシンも変更しない)。
argument-hint: "[root-directory]"
disable-model-invocation: true
---

# Find Next Work

引数: $ARGUMENTS

1. このファイルと同じディレクトリにある `scan.sh $ARGUMENTS` を実行する。失敗したら理由を伝えて止まる。対象のリポジトリと出力の形式はスクリプト冒頭のコメントを参照する。
2. 同じディレクトリにある `scan_machine.sh` を引数なしで実行する。失敗したら理由を報告に含め、残りの手順は続ける。出力の形式はスクリプト冒頭のコメントを参照する。
3. `todo-file` のTODO.mdと `todo-comment` の行を読み、見出しや説明文などTODOではないものを除く。
4. 待ち条件のある項目は、条件が満たされたかを確かめる。パッケージの公開状況、issueの状態、ローカルのバージョンなど、できるだけ軽い方法で調べ、調べた事実と推測を分けて書く。バージョンを固定した依存は、固定した版ではなく、更新で取り込める最新の版で条件を確かめる。
5. `workflow-failed` の実行は、そのリポジトリで `gh run view <run-id> --log-failed` で原因を確かめる。依存の更新の検出による失敗は、ログで検出された版が、リモートのデフォルト・ブランチのファイルにすでに入っているかを照合する。入っていれば取り込み済みとして待ち状態のものとし、ワークフローに `workflow_dispatch` があれば、定期実行を待たずに `gh workflow run` で新しく実行する `!` コマンドを報告の最後に示す。入っていなければ、コードの問題と同じく今取りかかれるものとする。外部のサービスの障害のような一時的な失敗は待ち状態のものとする。一時的な失敗のうち、定期実行で再チェックされるワークフローは再実行を求めず、それ以外は利用者にWeb画面からの再実行を頼む。今取りかかれる依存の更新があれば、報告の最後に、該当するリポジトリをすべて空白で区切った1行の `/update-deps <repository>...` を示す。
6. `scan_machine.sh` の結果は、原因や対象を読み取りだけの操作で確かめる。
   - `packages-upgradable`: 各パッケージの取得元(`apt-cache policy`)が自動更新の対象(`apt-config dump` の `Unattended-Upgrade`)に含まれるかで、自動と手動に分ける。`package-lists-stale` もあれば、一覧が古く、ほかにも更新がありうることを添える。
   - `unit-failed`: `systemctl status` と `journalctl -u`(ユーザーのユニットは `--user` を付ける)で原因を確かめる。
   - `disk-low`: `docker system df` で減らせる量も示す。
7. ファイルは変更しない。マシンの更新、再起動、削除もせず、報告だけにする。動かして確かめる必要がある項目は、そのリポジトリのセッションへの引き継ぎ事項をまとめるところまでにする。
8. 次の3つに分けて報告する。
   - 今取りかかれるもの: uncommitted、ahead、behind、no-upstream、stash、待ち条件のないTODO、待ち条件が満たされたTODO、原因に対処が要るworkflow-failed、reboot-required、手動で更新するpackages-upgradable、package-lists-stale、unit-failed、mise-problem、disk-low
   - 待ち状態のもの: 何を待っているかと確認した結果。自動更新の対象のpackages-upgradableと、自動更新で解消するmise-problem(新しい版の通知など)を含む
   - 確認した範囲: リポジトリの数、`clean` だったもの、`fetch-failed` だったもの、`workflow-unknown` だったものとその理由、マシンの確認の結果(`clean`、または `check-skipped` の項目と理由)
