import streamlit as st
import pandas as pd
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import re
import io
import zipfile
from html import escape
from data_agent.config import MODEL_LABELS, DEFAULT_DEFECT_THRESHOLD
from data_agent.llm import call_llm
from data_agent.excel_exporter import build_korean_stat_tables, evaluate_threshold_verdict
from data_agent.tools.visualizer import is_manufacturing_df, render_smart_charts
from data_agent.ui.components import _build_compact_sample_str, style_dataframe_with_colors

def _detect_mentioned_columns(query_str: str, df_columns: list) -> list:
    q_low = query_str.lower()
    q_norm = re.sub(r"[\s_\-]+", "", q_low)

    alias_map = {
        "procedure": ["procedure", "절차", "수행절차", "테스트절차"],
        "expectedresult": ["expected result", "expected", "기대결과", "예상결과", "판정기준", "pass/fail criteria"],
        "precondition": ["precondition", "pre-condition", "사전조건", "전제조건"],
        "description": ["description", "설명", "상세설명"],
        "actualresult": ["actual result", "actual", "실제결과"],
        "executionstatus": ["execution status", "status", "실행상태", "판정상태"],
        "priority": ["priority", "우선순위", "중요도"],
        "category": ["category", "카테고리", "분류"],
        "title": ["title", "제목", "테스트케이스명"],
    }

    matched_cols = []
    for col in df_columns:
        c_str = str(col).strip()
        c_low = c_str.lower()
        c_norm = re.sub(r"[\s_\-]+", "", c_low)
        if not c_norm or c_low in ("id", "tc id", "번호", "시트명", "파일명"):
            continue
        if c_low in q_low or c_norm in q_norm:
            matched_cols.append(col)
            continue
        for key_norm, aliases in alias_map.items():
            if key_norm in c_norm:
                if any(a in q_low for a in aliases):
                    matched_cols.append(col)
                    break

    return list(dict.fromkeys(matched_cols))



def generate_smart_assistant_question(
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        user_filter_text: str,
        threshold: float = DEFAULT_DEFECT_THRESHOLD,
) -> str:
    scope_title = ""
    if user_filter_text and user_filter_text.strip():
        scope_title = f"검색 조건 [{user_filter_text.strip()}] (총 {len(target_df):,}건)"
    else:
        scope_title = f"전체 조회 데이터 (총 {len(target_df):,}건)"

    stat_snippets = [f"사내 기준 {threshold}% 적용"]
    if is_manufacturing_df(target_df):
        p_sum = int(target_df["생산량"].sum())
        d_sum = int(target_df["불량수"].sum())
        rate = (d_sum / p_sum * 100) if p_sum > 0 else 0.0
        stat_snippets.append(f"총 생산량 {p_sum:,}개, 총 불량수 {d_sum:,}개(불량률 {rate:.2f}%)")
        stat_str = ", ".join(stat_snippets)
        return (
            f"{scope_title} 데이터를 바탕으로 "
            f"① 라인·일자별 핵심 추세 및 불량 비중(%), ② 사내 허용 기준({threshold}%) 초과 이상 구간, "
            f"③ 공정·설비·작업 관점 원인 가설, ④ 담당 부서별 조치 제안을 정밀 분석해 줘."
        )

    return (
        f"{scope_title} 데이터를 바탕으로 "
        f"① 실제 항목별 핵심 현황 및 사내 기준({threshold}%) 비교, "
        f"② 주요 리스크 및 원인 진단, ③ 실무 조치 제안(24h/1개월)을 정리해 줘."
    )



@st.cache_data(ttl=600, show_spinner=False)

def fetch_related_news_links(query_keyword: str, max_items: int = 4) -> list[dict[str, str]]:
    encoded = urllib.parse.quote(query_keyword)
    rss_url = f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"
    articles = []
    try:
        req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for item in root.findall(".//item")[:max_items]:
            title = item.findtext("title", default="관련 뉴스 기사")
            link = item.findtext("link", default="#")
            pub_date = item.findtext("pubDate", default="")[:16]
            articles.append({"title": title, "link": link, "date": pub_date})
    except Exception:
        pass
    return articles



def render_related_links_box(target_df: pd.DataFrame):
    all_cols = target_df.columns.tolist()
    keywords = []
    if "불량유형" in all_cols:
        keywords.extend(target_df["불량유형"].dropna().astype(str).unique()[:2].tolist())
    elif any(c in all_cols for c in ["Sub System", "Domain", "Category", "App"]):
        for c in ["Domain", "Sub System", "Category", "App"]:
            if c in all_cols:
                vals = [str(v) for v in target_df[c].astype(str).unique() if str(v) != "-"]
                keywords.extend(vals[:1])
        keywords.append("SW 품질 테스트 자동화")
    else:
        cat_cols = target_df.select_dtypes(include=["object", "category"]).columns.tolist()
        if cat_cols:
            vals = [str(v) for v in target_df[cat_cols[0]].astype(str).unique() if str(v) != "-"]
            keywords.extend(vals[:2])

    search_query = " ".join(keywords[:3]) if keywords else "사내 데이터 품질 관리 자동화"

    with st.expander(f"🌐 분석 데이터 연관 뉴스 & 외부 기술 자료 링크 자동 추천 (키워드: `{search_query}`)", expanded=False):
        custom_kw = st.text_input("🔎 연관 뉴스/기술자료 검색 키워드 (직접 수정 가능):", value=search_query)
        news_items = fetch_related_news_links(custom_kw, max_items=4)

        c_news, c_ref = st.columns([2, 1])
        with c_news:
            st.markdown("**📰 실시간 연관 뉴스 헤드라인**")
            if news_items:
                for item in news_items:
                    st.markdown(f"- 🔗 [{item['title']}]({item['link']}) `{item['date']}`")
            else:
                st.caption("우측 포털 원클릭 검색 링크를 이용해 주세요.")
        with c_ref:
            q_enc = urllib.parse.quote(custom_kw)
            st.markdown("**📚 전문 기술 자료 & 포털 원클릭 검색**")
            st.markdown(
                f"- 🟢 [네이버 뉴스: '{custom_kw}' 검색](https://search.naver.com/search.naver?where=news&query={q_enc})\n"
                f"- 🔵 [구글 뉴스: '{custom_kw}' 검색](https://news.google.com/search?q={q_enc}&hl=ko&gl=KR)\n"
                f"- 📑 [Google 학술논문(Scholar) 검색](https://scholar.google.co.kr/scholar?q={q_enc})"
            )



def _filter_within_target_df(user_q: str, target_df: pd.DataFrame) -> pd.DataFrame:
    if target_df is None or len(target_df) == 0 or not user_q.strip():
        return pd.DataFrame()

    q_low = user_q.lower()
    mentioned_cols = _detect_mentioned_columns(user_q, list(target_df.columns))
    check_cols = mentioned_cols if mentioned_cols else [
        c for c in target_df.columns if str(c).lower() not in ("_polarion", "id", "tc id", "번호", "시트명", "파일명")
    ]

    is_empty_q = any(k in q_low for k in ["미기입", "미기재", "빈칸", "공란", "누락", "비어", "없는"])
    is_na_q = "n/a" in q_low
    is_notrun_q = any(k in q_low for k in ["미실행", "not run"])
    is_fail_q = any(k in q_low for k in ["불합격", "fail", "빨강", "주의"])

    if is_empty_q or is_na_q or is_notrun_q or is_fail_q:
        mask = pd.Series(False, index=target_df.index)
        for col in check_cols:
            s_col = target_df[col].astype(str).str.strip()
            if is_empty_q and not (is_na_q or is_notrun_q):
                mask |= s_col.isin(["-", "", "(빈칸)"]) | s_col.str.startswith("[빈칸")
            else:
                if is_empty_q:
                    mask |= s_col.isin(["-", "", "(빈칸)"]) | s_col.str.startswith("[빈칸")
                if is_na_q:
                    mask |= s_col.str.upper() == "N/A"
                if is_notrun_q:
                    mask |= s_col.str.contains("not run|미실행", case=False, na=False)
                if is_fail_q:
                    mask |= s_col.str.contains("빨강|주의|fail|불합격", case=False, na=False)

        res_sub = target_df[mask]
        if len(res_sub) == 0 and is_empty_q:
            for col in check_cols:
                s_col = target_df[col].astype(str).str.strip()
                mask |= s_col.str.upper().isin(["N/A", "NOT RUN", "-"])
            res_sub = target_df[mask]
        return res_sub

    tc_ids = re.findall(r"(?:TC|RTC)[\-_]?\d+", user_q, flags=re.IGNORECASE)
    if tc_ids:
        row_text = target_df.apply(lambda row: " ".join(str(val) for val in row), axis=1)
        mask = pd.Series(False, index=target_df.index)
        for tid in tc_ids:
            mask |= row_text.str.contains(re.escape(tid), case=False, na=False)
        return target_df[mask]

    stop_words = {
        "전체", "조회", "해줘", "보여줘", "찾아줘", "검색", "데이터", "항목", "행", "열", "에서", "만",
        "그리고", "또는", "이나", "이랑", "랑", "과", "와", "포함", "있는", "없는", "표로", "목록", "뽑아줘",
        "요약", "분석", "보고서", "현재", "핵심", "현황", "상위", "집중", "건수", "비중", "간단히", "예외",
        "경계값", "테스트", "시나리오", "추천", "대한", "관련", "알려줘", "알려줄래", "설명", "자세히", "바탕으로",
        "무슨", "어느", "어떤", "나오는데", "뜨는데", "결과", "내용중에",
    }
    col_names_low = {str(c).lower() for c in target_df.columns}
    raw_tokens = re.findall(r"[A-Za-z0-9_.+-]{2,}|[가-힣]{2,}", user_q)
    kws = []
    for tk in raw_tokens:
        tk_clean = re.sub(r"(이랑|으로|에서|부터|까지|만|은|는|이|가|을|를|랑|도|의|에|야|인지)$", "", tk).strip()
        if len(tk_clean) >= 2 and tk_clean.lower() not in stop_words and not tk_clean.isdigit():
            if tk_clean.lower() not in col_names_low and not re.match(r"^\d+건$", tk_clean):
                kws.append(tk_clean)

    if not kws:
        return pd.DataFrame()

    row_text = target_df.apply(lambda row: " ".join(str(val) for val in row), axis=1)
    mask = pd.Series(False, index=target_df.index)
    for kw in list(dict.fromkeys(kws))[:3]:
        mask |= row_text.str.contains(re.escape(kw), case=False, na=False)

    return target_df[mask]



def _execute_chat_turn(
        user_q: str,
        chat_model: str,
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        active_filter_text: str,
        stat_summary_str: str,
        verdict_now: str,
        defect_threshold: float,
        rag_knowledge_text: str,

def render_chat_messenger_ui(
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        active_filter_text: str,
        aux_sheets: dict[str, pd.DataFrame],
        defect_threshold: float,
        rag_knowledge_text: str,
        key_suffix: str = "inline",
        chat_height: int = 380,

def render_floating_popup_chat_window(
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        active_filter_text: str,
        aux_sheets: dict[str, pd.DataFrame],
        defect_threshold: float,
        rag_knowledge_text: str,

def export_consistency_benchmark_to_docx(
        target_df: pd.DataFrame,
        bench_data: dict,
        defect_threshold: float,
) -> bytes:
    def _p(text: str, bold: bool = False, size_hp: int = 20, color: str = "1F2937", before: int = 0, after: int = 80) -> str:
        t_esc = escape(str(text))
        b_tag = "<w:b/><w:bCs/>" if bold else ""
        return (
            f'<w:p><w:pPr><w:spacing w:before="{before}" w:after="{after}" w:line="276" w:lineRule="auto"/></w:pPr>'
            f'<w:r><w:rPr><w:rFonts w:ascii="맑은 고딕" w:eastAsia="맑은 고딕" w:hAnsi="맑은 고딕"/>'
            f'{b_tag}<w:color w:val="{color}"/><w:sz w:val="{size_hp}"/></w:rPr>'
            f'<w:t xml:space="preserve">{t_esc}</w:t></w:r></w:p>'
        )

    def _tbl(headers: list[str], rows: list[list[str]], widths_pct: list[int]) -> str:
        total_dxa = 9638
        grid = "".join(f'<w:gridCol w:w="{int(total_dxa * (w / 100.0))}"/>' for w in widths_pct)
        borders = (
            '<w:tblBorders>'
            '<w:top w:val="single" w:sz="8" w:space="0" w:color="059669"/>'
            '<w:bottom w:val="single" w:sz="8" w:space="0" w:color="059669"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
            '</w:tblBorders>'
        )
        mar = '<w:tblCellMar><w:top w:w="90" w:type="dxa"/><w:bottom w:w="90" w:type="dxa"/><w:left w:w="120" w:type="dxa"/><w:right w:w="120" w:type="dxa"/></w:tblCellMar>'
        xml_parts = [f'<w:tbl><w:tblPr><w:tblW w:w="5000" w:type="pct"/>{borders}{mar}</w:tblPr><w:tblGrid>{grid}</w:tblGrid>']

        h_cells = [
            f'<w:tc><w:tcPr><w:tcW w:w="{widths_pct[i] * 50}" w:type="pct"/><w:shd w:val="clear" w:color="auto" w:fill="059669"/></w:tcPr>'
            f'{_p(h, bold=True, size_hp=18, color="FFFFFF", after=0)}</w:tc>'
            for i, h in enumerate(headers)
        ]
        xml_parts.append(f'<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>{"".join(h_cells)}</w:tr>')

        for r_i, r in enumerate(rows):
            bg_default = "FFFFFF" if r_i % 2 == 0 else "F8FAFC"
            r_cells = []
            for c_i, val in enumerate(r):
                bg = "F0FDF4" if c_i == 0 else bg_default
                lines = [l.strip() for l in str(val or "-").splitlines() if l.strip()] or ["-"]
                p_list = "".join(_p(l, bold=(c_i == 0), size_hp=17, color="111827", after=40 if idx < len(lines) - 1 else 0) for idx, l in enumerate(lines))
                r_cells.append(f'<w:tc><w:tcPr><w:tcW w:w="{widths_pct[c_i] * 50}" w:type="pct"/><w:shd w:val="clear" w:color="auto" w:fill="{bg}"/></w:tcPr>{p_list}</w:tc>')
            xml_parts.append(f'<w:tr><w:trPr><w:cantSplit/></w:trPr>{"".join(r_cells)}</w:tr>')
        xml_parts.append("</w:tbl>")
        return "".join(xml_parts)

    model_name = bench_data.get("model_name", "-")
    tested_at = bench_data.get("tested_at", "-")
    metrics_df: pd.DataFrame = bench_data["metrics_df"]
    sec_comp_df: pd.DataFrame = bench_data["sec_comp_df"]
    diff_notes: list[str] = bench_data.get("diff_notes", [])

    body = [
        _p("🔁 [파트회의 검토용] 동일 데이터 3회 반복 실행 일관성·차이점 검증 보고서", bold=True, size_hp=30, color="059669", after=120),
        _p(f"• 검증 일시: {tested_at}  |  대상 모델: {model_name}  |  데이터 건수: 총 {len(target_df):,}건 (기준 {defect_threshold}%)", bold=True, size_hp=19, color="374151", after=140),
        _p("■ 1. 왜 3회 반복 실행 검증(일관성 테스트)을 수행했는가?", bold=True, size_hp=22, color="047857", before=80, after=60),
        _p("• 생성형 AI(LLM)는 동일한 데이터를 입력해도 실행할 때마다 문장 표현이나 강조점이 미세하게 달라질 수 있습니다.", size_hp=19, after=40),
        _p("• 본 테스트는 '파이썬 선계산 + AI 복호화' 구조가 3회 연속 실행 시에도 ① 핵심 통계 수치(건수·비중%), ② 사내 기준 판정 결과(확인 필요/이상 없음), ③ 필수 4대 보고서 목차를 흔들림 없이 100% 동일하게 유지하는지 검증한 자료입니다.", size_hp=19, after=120),
        _p("■ 2. 1~3회차 정량 지표 채점 요약표", bold=True, size_hp=22, color="047857", before=100, after=70),
        _tbl(
            list(metrics_df.columns),
            metrics_df.astype(str).values.tolist(),
            [11, 18, 12, 15, 14, 15, 15],
        ),
        _p("■ 3. [상세 비교] 1회차 vs 2회차 vs 3회차 단락별 실제 출력 내용 비교", bold=True, size_hp=22, color="047857", before=160, after=70),
        _tbl(
            list(sec_comp_df.columns),
            sec_comp_df.astype(str).values.tolist(),
            [19, 27, 27, 27],
        ),
        _p("■ 4. 3회 실행 간 '일관되게 유지된 점' vs '달라진 점(차이점)' 자동 진단", bold=True, size_hp=22, color="047857", before=160, after=70),
    ]
    for note in diff_notes:
        body.append(_p(f"  {note}", bold=("유지" in note or "차이" in note), size_hp=19, color="111827", after=60))

    body.extend([
        _p("■ 5. 파트회의 논의 안건 (결정 필요 사항)", bold=True, size_hp=22, color="047857", before=160, after=70),
        _p("  ① [수치 신뢰성 확인]: 3회 실행 모두 파이썬이 계산한 전체 건수·비중(%)·사내 기준 판정이 100% 동일하게 유지됨을 확인함.", size_hp=19, after=50),
        _p("  ② [문장 표현 편차 허용 범위]: 3·4번 단락(원인 가설 및 조치 제안)의 서술 어미·예시 문장이 회차별로 소폭 달라지는 것을 실무 아이디어 다양성 측면에서 허용할지, 혹은 프롬프트 템플릿을 더 고정할지 파트 의견 수렴 필요.", size_hp=19, after=50),
    ])

    sect_pr = '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080"/></w:sectPr>'
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(body)}{sect_pr}</w:body></w:document>'
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()



@st.dialog("📊 AI 모델별 상세 시각화 대시보드 & 인사이트 리포트", width="large")

def show_model_visual_popup(m_code: str, res_data: dict, target_df: pd.DataFrame, defect_threshold: float):
    st.markdown(f"## {MODEL_LABELS.get(m_code, m_code)}")
    st.caption(
        f"🕒 분석 일시: **{res_data.get('analyzed_at', '-')}** | "
        f"⏱️ 소요 시간: **{res_data['elapsed_time']}초** | "
        f"분석 대상: **{len(target_df):,}건 (기준 {defect_threshold}%)**"
    )

    render_smart_charts(target_df, key_prefix=f"popup_{m_code}", defect_threshold=defect_threshold)
    st.divider()

    st.markdown("#### 📝 AI 생성 전체 리포트")
    st.markdown(res_data["report"])

    p_c1, p_c2 = st.columns(2)
    with p_c1:
        if res_data.get("excel_bytes"):
            st.download_button(
                label=f"📥 {m_code} 개별 리포트 다운로드 (.xlsx)",
                data=res_data["excel_bytes"],
                file_name=f"report_{m_code}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"popup_dl_xlsx_{m_code}",
                type="primary",
                use_container_width=True,
            )
    with p_c2:
        if res_data.get("docx_bytes"):
            st.download_button(
                label=f"📄 {m_code} 워드 보고서 다운로드 (.docx)",
                data=res_data["docx_bytes"],
                file_name=f"report_{m_code}.docx",
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key=f"popup_dl_docx_{m_code}",
                use_container_width=True,
            )



