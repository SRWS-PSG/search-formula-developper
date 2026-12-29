import sys
from pathlib import Path
import time
from typing import Dict, List, Optional, Tuple
import argparse
import os
import re
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'utils'))
import pubmed_esearch


def get_pubmed_results(query: str, retmax: int = 9999) -> Dict:
    """
    PubMed E-utilities APIを使用して検索クエリの結果件数とPMIDを取得する
    """
    params = {
        'db': 'pubmed',
        'term': query,
        'retmode': 'json',
        'retmax': retmax,
        'usehistory': 'y'
    }

    try:
        result = pubmed_esearch.esearch(params)
        return {
            'count': int(result['count']),
            'ids': result.get('idlist', []),
            'query': query,
            'message': 'Success',
            'warninglist': result.get('warninglist') or {},
            'webenv': result.get('webenv', ''),
            'querykey': result.get('querykey', '')
        }

    except pubmed_esearch.EsearchError as e:
        return {
            'count': None,
            'ids': [],
            'query': query,
            'message': f'Error: {str(e)}',
            'webenv': '',
            'querykey': ''
        }

def fetch_all_records(pmids: List[str]) -> Optional[Tuple[List[Dict], List[Dict], List[Dict]]]:
    """
    PMIDリストから全レコードを取得
    Returns: (all_records, records_with_abstract, records_without_abstract)
    """
    all_records = []
    records_with_abstract = []
    records_without_abstract = []

    # PMIDを100件ずつ処理
    batch_size = 100
    for i in range(0, len(pmids), batch_size):
        batch_pmids = pmids[i:i + batch_size]
        params = {
            'db': 'pubmed',
            'id': ','.join(batch_pmids),
            'rettype': 'medline',
            'retmode': 'text'
        }

        try:
            medline_data = pubmed_esearch.efetch(params)
        except pubmed_esearch.EsearchError as e:
            print(f"EFetch failed ({i + 1}-{i + len(batch_pmids)}): {e}", file=sys.stderr)
            return None

        # 空行の有無にかかわらず、行頭のPMIDでレコードを区切る
        for entry in re.split(r'\n(?=PMID- )', medline_data):
            if not entry.startswith('PMID- '):
                continue
            pmid = entry.split('\n', 1)[0][6:].strip()
            record_data = {'pmid': pmid, 'medline': entry}
            all_records.append(record_data)
            if re.search(r'^AB  -', entry, re.MULTILINE):
                records_with_abstract.append(record_data)
            else:
                records_without_abstract.append(record_data)

        # API制限を考慮して待機
        time.sleep(0.4)

    return all_records, records_with_abstract, records_without_abstract

def export_to_ris(records: List[Dict], filename: str, output_dir: str) -> None:
    """
    MEDLINEレコードをRISファイルに変換して保存
    """
    # 出力ディレクトリが存在しない場合は作成
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir)

    filepath = os.path.join(output_dir, filename)

    with open(filepath, 'w', encoding='utf-8') as f:
        for record in records:
            entry = record['medline']

            # RISエントリの開始
            f.write('TY  - JOUR\n')

            # アブストラクトを蓄積するための変数
            abstract = []
            current_field = None

            for line in entry.split('\n'):
                if not line.strip():
                    continue

                # フィールドの開始行を検出
                if line[:4].strip():  # 新しいフィールドの開始
                    if current_field == 'AB' and abstract:
                        # アブストラクトの書き込み
                        f.write(f'AB  - {" ".join(abstract)}\n')
                        abstract = []
                    current_field = line[:4].strip()

                # アブストラクトの続きの行を処理
                if current_field == 'AB':
                    if line.startswith('AB  -'):
                        abstract.append(line.split('- ', 1)[1] if '- ' in line else '')
                    else:
                        abstract.append(line[6:])  # インデントを除去
                    continue

                # その他のフィールドの処理
                if line.startswith('PMID-'):
                    f.write(f'ID  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('TI  -'):
                    f.write(f'T1  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('AU  -'):
                    f.write(f'A1  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('JT  -'):
                    f.write(f'JF  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('DP  -'):
                    f.write(f'Y1  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('VI  -'):
                    f.write(f'VL  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('IP  -'):
                    f.write(f'IS  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('PG  -'):
                    f.write(f'SP  - {line.split("- ", 1)[1]}\n')
                elif line.startswith('DOI -'):
                    f.write(f'DO  - {line.split("- ", 1)[1]}\n')

            # エントリの最後でアブストラクトが残っている場合に書き込み
            if abstract:
                f.write(f'AB  - {" ".join(abstract)}\n')

            # RISエントリの終了
            f.write('ER  -\n\n')

def parse_search_formula_md(file_path: str) -> Tuple[Dict[str, str], str]:
    """
    search_formula.mdファイルを解析して、各行のクエリと最終クエリを取得する。
    PubMed/MEDLINE セクションのみを解析
    """
    line_queries: Dict[str, str] = {}
    final_query_structure = ""
    in_pubmed_section = False

    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()

    # PubMed/MEDLINEセクションを抽出
    pubmed_match = re.search(r'## 1\. PubMed/MEDLINE.*?(?=## \d+\.|$)', content, re.DOTALL)
    if not pubmed_match:
        return line_queries, final_query_structure

    pubmed_section = pubmed_match.group(0)

    # コードブロック内の検索式を抽出
    code_blocks = re.findall(r'```\n(.*?)\n```', pubmed_section, re.DOTALL)

    for i, block in enumerate(code_blocks, 1):
        # 複数行のORで繋がれた検索式を1つのクエリとして結合
        query_lines = []
        for line in block.split('\n'):
            line = line.strip()
            if line and not line.startswith('#'):
                # 末尾のORを削除
                line = re.sub(r'\s+OR\s*$', '', line)
                query_lines.append(line)

        if query_lines:
            combined_query = ' OR '.join(query_lines)
            line_queries[str(i)] = combined_query

    # 最終クエリは #1 AND #2 の形式を想定
    if len(line_queries) >= 2:
        final_query_structure = "#1 AND #2"

    return line_queries, final_query_structure

def build_final_query(structure: str, line_queries: Dict[str, str]) -> str:
    """
    最終クエリの構造と各行のクエリから最終的な検索式を構築する。
    """
    def replace_line_num(match):
        line_num = match.group(1)
        return f"({line_queries.get(line_num, '')})"

    expanded_query = re.sub(r"#(\d+)", replace_line_num, structure)
    return expanded_query

def main():
    parser = argparse.ArgumentParser(
        description="PubMed検索式を実行し、抄録付きレコードのみをRIS形式でエクスポート"
    )
    parser.add_argument(
        "--formula-file",
        type=str,
        required=True,
        help="検索式が記述されたMarkdownファイルのパス"
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="出力先ディレクトリ（デフォルト: formula-fileと同じディレクトリ/log/）"
    )
    args = parser.parse_args()

    # 出力ディレクトリの決定
    if args.output_dir:
        output_dir = args.output_dir
    else:
        # formula_fileと同じディレクトリの log/ フォルダ
        formula_dir = os.path.dirname(os.path.abspath(args.formula_file))
        output_dir = os.path.join(formula_dir, 'log')

    # 検索式の解析
    print(f"\n=== PubMed検索式の実行 ===")
    print(f"検索式ファイル: {args.formula_file}")

    try:
        line_queries, final_query_structure = parse_search_formula_md(args.formula_file)
    except (OSError, UnicodeError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1

    if not final_query_structure or not {'1', '2'}.issubset(line_queries):
        print("エラー: 検索式を解析できませんでした", file=sys.stderr)
        return 1

    final_query = build_final_query(final_query_structure, line_queries)
    print(f"\n最終検索式:")
    print(f"{final_query}\n")

    # 検索実行
    print("検索を実行中...")
    result = get_pubmed_results(final_query, retmax=9999)

    total_count = result['count']
    if total_count is None:
        print(f"ESearch failed: {result['message']}", file=sys.stderr)
        return 3

    pmids = result['ids']

    print(f"検索結果総数: {total_count:,}件")
    print(f"取得PMID数: {len(pmids):,}件")

    if total_count == 0:
        if result['querykey'] == '-1':
            messages = result['warninglist'].get('outputmessages') or []
            print("検索式エラー:", *messages, file=sys.stderr)
            return 1
        print("No results found.")
        return 0
    if total_count > 9999:
        print("PubMedのE-utilitiesでは1回の検索で9,999件までしか取得できません。"
              "出版年などで検索を分けてください。", file=sys.stderr)
        return 1

    # 全レコードを取得（抄録の有無に関わらず）
    print("\n全レコードを取得中...")
    records = fetch_all_records(pmids)
    if records is None:
        return 3
    all_records, records_with_abstract, records_without_abstract = records
    fetched = len(all_records)
    incomplete = fetched != total_count

    print(f"\n抄録あり: {len(records_with_abstract):,}件")
    print(f"抄録なし: {len(records_without_abstract):,}件")
    print(f"総レコード数: {len(all_records):,}件")

    # RISファイルにエクスポート
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    if incomplete:
        print(f"件数不一致: ESearch {total_count}件 / EFetch {fetched}件", file=sys.stderr)
        ris_filename = f'search_results_INCOMPLETE_{timestamp}.ris.partial'
    else:
        ris_filename = f'search_results_all_{timestamp}.ris'

    print("\nRISファイルを作成中...")
    export_to_ris(all_records, ris_filename, output_dir)
    output_path = os.path.join(output_dir, ris_filename)
    if incomplete:
        print(f"保存先: {output_path}（取り込みの対象にならないよう .ris.partial としました）", file=sys.stderr)
    else:
        print(f"[OK] 保存完了: {output_path}")
        print(f"   レコード数: {fetched}件")

    # サマリーファイルの作成
    summary_filename = f'search_summary_{timestamp}.md'
    summary_path = os.path.join(output_dir, summary_filename)

    with open(summary_path, 'w', encoding='utf-8') as f:
        f.write(f"# PubMed検索結果サマリー\n\n")
        f.write(f"<!--\n")
        f.write(f"Generated by: scripts/search/query_executor/export_with_abstracts.py\n")
        f.write(f"Command: python scripts/search/query_executor/export_with_abstracts.py --formula-file {args.formula_file}\n")
        f.write(f"Generated on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"-->\n\n")
        f.write(f"**検索日時:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        f.write(f"**検索式:**\n```\n{final_query}\n```\n\n")
        f.write(f"**結果:**\n")
        f.write(f"- 総ヒット数: {total_count:,}件\n")
        if incomplete:
            f.write("- 不完全（INCOMPLETE）: ESearchとEFetchの件数不一致\n")
        f.write(f"- 取得レコード数: {fetched:,}件\n")
        for label, group in (("抄録あり", records_with_abstract), ("抄録なし", records_without_abstract)):
            percent = len(group) / fetched * 100 if fetched else 0
            f.write(f"- {label}: {len(group):,}件 ({percent:.1f}%)\n")
        f.write("\n")
        f.write(f"**出力ファイル:**\n")
        f.write(f"- RIS: `{ris_filename}` (全{len(all_records)}件)\n")

    if incomplete:
        return 4
    print(f"[OK] サマリー保存完了: {summary_path}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
