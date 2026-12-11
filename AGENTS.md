# AIエージェント向けの決まり

このファイルは、リポジトリを変更するAIエージェント（Claude、Codex、ChatGPT、Copilotなど）向けです。手法の利用者向けの説明は `docs/` にあります。

- 作業の手順（毎回pull、作業後はPR・CI確認・自己レビュー・マージ）: [.github/development/workflow.md](.github/development/workflow.md)
- コーディングルール（必ず従う）: [.github/development/coding-rules.md](.github/development/coding-rules.md)

作業に必要な文書だけを読み、ここに規則を書き足さないでください。

## サブエージェントの使い方

- 実装（コード・テスト・スクリプトの作成と修正）は必ずサブエージェントが行う。主担当は設計・依頼文・結果の確認を受け持つ。
- 担当: `implementer`（haiku、基本）、`implementer-sonnet`（複数ファイル・込み入った不具合）、`implementer-opus`（設計をまたぐ難所。指定を許可済み）。
- 調査や長い出力の要約は読み取り専用のサブエージェントに分け、結論だけを受け取る。
- 同じファイルを複数のエージェントに同時に編集させない。サブエージェントから別のサブエージェントを起動しない。
- 返ってきた結果は、重要な点だけ主担当が原典で確認する。

