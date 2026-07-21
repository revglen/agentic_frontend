import requests
import streamlit as st
import json

st.set_page_config(
   page_title="Mumbai Redevelopment AI",
   page_icon="🏢",
   layout="wide"
)

BACKEND_URL = st.secrets.get("BACKEND_URL", "http://localhost:8000")

st.title("🏢 Mumbai Housing Society Redevelopment Assistant")
st.caption(
   "Ask questions about your society's documents. compare developer proposals, "
   "track regulatory status, and research market rates - all in one place"
)

if "known_labels" not in st.session_state:
    st.session_state.known_labels = []  # [{"label": str, "filename": str}]


def _remember_label(label: str, filename: str):
    if label and not any(d["label"] == label for d in st.session_state.known_labels):
        st.session_state.known_labels.append({"label": label, "filename": filename})


def upload_document(file, label: str) -> dict:
    """POSTs a file to /upload with the given label, updates known_labels on
    success, and returns the parsed JSON response. Raises on failure."""
    files = {"file": (file.name, file.getvalue())}
    data = {"label": label}
    resp = requests.post(f"{BACKEND_URL}/upload", files=files, data=data, timeout=120)
    resp.raise_for_status()
    result = resp.json()
    _remember_label(label, result.get("filename", file.name))
    return result


def render_upload_section(*, key_prefix: str, caption: str, default_label: str = ""):
    """Renders a small 'upload a document, tag it with a label' widget and a
    multiselect of previously uploaded labels to include. Returns the list
    of labels the user currently has selected."""
    with st.expander("📎 Upload documents", expanded=False):
        st.caption(caption)
        file = st.file_uploader(
            "PDF or text file", type=["pdf", "txt"], key=f"{key_prefix}_file"
        )
        label = st.text_input(
            "Label for this document",
            value=default_label,
            placeholder="e.g. developer_a_proposal",
            key=f"{key_prefix}_label",
        )
        if st.button("Upload & index", key=f"{key_prefix}_upload_btn"):
            if not file:
                st.warning("Choose a file first.")
            elif not label.strip():
                st.warning("Give this document a label so you can select it below.")
            else:
                with st.spinner("Uploading and indexing..."):
                    try:
                        result = upload_document(file, label.strip())
                        st.success(f"Indexed {result['chunks_added']} chunks from {result['filename']}")
                    except Exception as e:
                        st.error(f"Upload failed: {e}")

    known = [d["label"] for d in st.session_state.known_labels]
    if not known:
        st.caption("No documents uploaded yet this session -- upload above, or type a label manually below.")
        manual = st.text_input(
            "Or include a document by label (from an earlier session)",
            key=f"{key_prefix}_manual_label",
        )
        return [manual.strip()] if manual.strip() else []

    return st.multiselect(
        "Include these uploaded documents",
        options=known,
        default=[],
        key=f"{key_prefix}_selected_labels",
        format_func=lambda lbl: next(
            (f"{lbl}  ({d['filename']})" for d in st.session_state.known_labels if d["label"] == lbl), lbl
        ),
    )


with st.sidebar:
    st.header("⚙️ Settings")
    st.text_input("Backend URL", value=BACKEND_URL, key="backend_url_display", disabled=True)
    st.markdown("---")
    st.subheader("📤 Upload a society document")
    st.caption("For general society docs (bylaws, AGM minutes, etc.) used by Document Q&A and Research.")
    uploaded_file = st.file_uploader("PDF or text type", type=["pdf", "txt"])

    doc_label = st.text_input(
        "Label (Optional)",
        placeholder="e.g. developer_proposal_A, society_bylaws, agm_minutes_2024",
    )

    if uploaded_file is not None and st.button("Ingest Document"):
        with st.spinner("Uploading and indexing..."):
            try:
                result = upload_document(uploaded_file, doc_label)
                st.success(f"Indexed {result['chunks_added']} chunks from {result['filename']}")
            except Exception as e:
                st.error(f"Upload failed: {e}")

tab_research, tab_compare, tab_compliance = st.tabs(
  ["🔎 Research (Docs + Web)", "⚖️ Compare Proposals", "✅ Compliance Tracker"])

# ---------------------------------------------------------------------------
# Shared helpers used by every streaming tab below.
# ---------------------------------------------------------------------------

def make_token_stream(url: str, payload: dict, result_box: dict):
    """Returns a generator suitable for st.write_stream() that POSTs to a
    backend SSE endpoint (one that yields `data: {...}\\n\\n` lines with
    {"type": "token"|"done"|"error", ...} payloads), yields text chunks as
    they arrive, and stashes the final "done"/"error" event into
    `result_box["meta"]` as a side effect."""

    def token_stream():
        try:
            with requests.post(url, json=payload, stream=True, timeout=180) as resp:
                try:
                    resp.raise_for_status()
                except requests.exceptions.HTTPError as e:
                    # Surface the backend's actual error body (main.py's exception
                    # handlers always return JSON like {"error": ..., "message": ...})
                    # instead of just requests' generic "4xx Client Error" text.
                    try:
                        body = resp.json()
                        detail = body.get("message") or body.get("detail") or str(body)
                    except ValueError:
                        detail = resp.text[:500] or str(e)
                    result_box["meta"] = {"error": detail}
                    yield f"\n\n⚠️ Request failed ({resp.status_code}): {detail}"
                    return

                got_any_line = False
                for line in resp.iter_lines(decode_unicode=True):
                    if not line or not line.startswith("data: "):
                        continue
                    got_any_line = True
                    raw = line[len("data: "):]
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError as e:
                        # Don't let one malformed line kill the whole response --
                        # report it (truncated) so it's debuggable, then keep going.
                        logging_hint = raw[:300]
                        result_box.setdefault("bad_lines", []).append(logging_hint)
                        yield f"\n\n⚠️ Couldn't parse a response chunk ({e}): `{logging_hint}`"
                        continue

                    if event.get("type") == "token":
                        yield event.get("content", "")
                    elif event.get("type") == "done":
                        result_box["meta"] = event
                    elif event.get("type") == "error":
                        result_box["meta"] = {"error": event.get("detail", "Unknown error")}
                        yield f"\n\n⚠️ {event.get('detail', 'Unknown error')}"

                if not got_any_line and result_box.get("meta") is None:
                    result_box["meta"] = {"error": "empty response from backend"}
                    yield "\n\n⚠️ The backend returned an empty response (no SSE data received)."
        except requests.exceptions.RequestException as e:
            # Connection refused, timeout, DNS failure, etc. -- backend likely
            # isn't running or BACKEND_URL is wrong.
            result_box["meta"] = {"error": str(e)}
            yield f"\n\n⚠️ Couldn't reach the backend at {url}: {e}"
        except Exception as e:
            result_box["meta"] = {"error": str(e)}
            yield f"\n\n⚠️ Request failed: {e}"

    return token_stream


def run_chat_tab(*, session_key, endpoint, build_payload, render_meta, input_placeholder, chat_key):
    """Renders a full chat-style tab: history, a chat_input box, and a
    streaming call to `endpoint` for every new user message.

    build_payload(user_text) -> dict is called to build the JSON body sent
    to the backend -- it can read other widget state (checkboxes,
    multiselects) from st.session_state as needed. render_meta(meta) draws
    whatever extra info the "done" event carries (retrieved context, web
    results used, etc).
    """
    if session_key not in st.session_state:
        st.session_state[session_key] = []  # [{"role", "content", "meta"}]

    for msg in st.session_state[session_key]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg.get("meta"):
                render_meta(msg["meta"])

    user_text = st.chat_input(input_placeholder, key=chat_key)

    if user_text:
        st.session_state[session_key].append({"role": "user", "content": user_text})
        with st.chat_message("user"):
            st.markdown(user_text)

        result_box = {"meta": None}
        payload = build_payload(user_text)

        with st.chat_message("assistant"):
            token_stream = make_token_stream(f"{BACKEND_URL}{endpoint}", payload, result_box)
            full_text = st.write_stream(token_stream())
            meta = result_box["meta"]
            assistant_meta = None
            if meta and "error" not in meta:
                assistant_meta = meta
                render_meta(assistant_meta)

        st.session_state[session_key].append({
            "role": "assistant",
            "content": full_text,
            "meta": assistant_meta,
        })


# --- Tab 0: Research (Docs + Web) -- already streaming/chat-based ---------
with tab_research:
    st.subheader("Ask a redevelopment or society question")
    st.caption(
        "Checks your uploaded society documents first. Only searches the live web "
        "if what's in your documents isn't enough to answer — and tells you which "
        "source each part of the answer came from."
    )

    if "research_messages" not in st.session_state:
        st.session_state.research_messages = []  # [{"role","content","meta"}]

    def render_research_meta(meta):
        if not meta:
            return
        if meta["used_live_search"]:
            st.info("🌐 Your documents weren't enough — ran a fresh live web search (now cached for next time).")
        elif meta["used_cache"]:
            st.info("💾 Your documents weren't enough — reused a cached prior web search (no new API call).")
        else:
            st.success("📄 Answered fully from your society documents — no web search needed.")

        with st.expander("Show retrieved sources"):
            st.markdown("**From society documents:**")
            st.text(meta["doc_context"] or "(none)")
            if meta["used_cache"] or meta["used_live_search"]:
                st.markdown("**From web research (live or cached):**")
                st.text(meta["web_context"])

    for msg in st.session_state.research_messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            render_research_meta(msg.get("meta"))

    research_question = st.chat_input(
        "e.g. What is the current RERA status of our project, and what does our agreement say about the corpus fund timeline?",
        key="research_chat_input",
    )

    if research_question:
        st.session_state.research_messages.append({"role": "user", "content": research_question})
        with st.chat_message("user"):
            st.markdown(research_question)

        history_payload = [
            {"role": m["role"], "content": m["content"]}
            for m in st.session_state.research_messages[:-1]
        ]

        result_box = {"meta": None}
        token_stream = make_token_stream(
            f"{BACKEND_URL}/redevelopment/research_stream",
            {"question": research_question, "history": history_payload},
            result_box,
        )

        with st.chat_message("assistant"):
            full_text = st.write_stream(token_stream())
            meta = result_box["meta"]
            assistant_meta = None
            if meta and "error" not in meta:
                assistant_meta = {
                    "used_cache": meta["used_cache"],
                    "used_live_search": meta["used_live_search"],
                    "doc_context": meta["doc_context"],
                    "web_context": meta["web_context"],
                }
                render_research_meta(assistant_meta)

        st.session_state.research_messages.append({
            "role": "assistant",
            "content": full_text,
            "meta": assistant_meta,
        })

# --- Tab 1: Compare Proposals ----------------------------------------------
with tab_compare:
    st.subheader("Compare developer redevelopment proposals")
    st.caption(
        "Upload each developer's proposal below (tag each with its own label, e.g. "
        "developer_a_proposal / developer_b_proposal), select which ones to include, "
        "then send a chat message describing what to focus the comparison on. You can "
        "also just paste proposal text directly in the chat instead of uploading."
    )

    selected_labels = render_upload_section(
        key_prefix="compare",
        caption="Upload a developer's proposal (PDF/txt) and give it a label, e.g. 'developer_a_proposal'.",
    )
    use_web = st.checkbox("Cross-check with live web research", value=True, key="compare_use_web")

    if selected_labels:
        st.caption(f"Will include uploaded documents: {', '.join(selected_labels)}")

    def render_compare_meta(meta):
        if meta.get("proposal_labels_used"):
            st.caption(f"📎 Included uploaded documents: {', '.join(meta['proposal_labels_used'])}")
        if meta.get("used_web_research"):
            st.info("🌐 Cross-checked against live web research.")
        else:
            st.caption("Web research was not requested for this comparison.")
        with st.expander("Show web research used"):
            st.text(meta.get("web_context") or "(none)")

    run_chat_tab(
        session_key="compare_messages",
        endpoint="/redevelopment/compare-proposals_stream",
        build_payload=lambda text: {
            "proposals_text": text,
            "use_web_research": st.session_state.compare_use_web,
            "proposal_labels": st.session_state.get("compare_selected_labels")
                or ([st.session_state["compare_manual_label"]] if st.session_state.get("compare_manual_label") else []),
        },
        render_meta=render_compare_meta,
        input_placeholder="Paste proposal details, or describe what to focus the comparison on, e.g. 'Compare payout ratio and timeline'",
        chat_key="compare_chat_input",
    )

# --- Tab 2: Compliance Tracker ----------------------------------------------
with tab_compliance:
    st.subheader("Check Regulatory / Approval Status")
    st.caption(
        "Upload supporting documents (RERA certificate, IOD, CC, NOCs) below, select which "
        "ones to include, then send project details as a chat message (society name, ward, "
        "developer name, known RERA number if any) to check RERA / MHADA / municipal status."
    )

    compliance_selected_labels = render_upload_section(
        key_prefix="compliance",
        caption="Upload a supporting document (PDF/txt) and give it a label, e.g. 'rera_certificate'.",
    )

    if compliance_selected_labels:
        st.caption(f"Will include uploaded documents: {', '.join(compliance_selected_labels)}")

    def render_compliance_meta(meta):
        if meta.get("doc_labels_used"):
            st.caption(f"📎 Included uploaded documents: {', '.join(meta['doc_labels_used'])}")
        with st.expander("Show web research used"):
            st.text(meta.get("search_results") or "(none)")

    run_chat_tab(
        session_key="compliance_messages",
        endpoint="/redevelopment/compliance-check_stream",
        build_payload=lambda text: {
            "project_details": text,
            "doc_labels": st.session_state.get("compliance_selected_labels")
                or ([st.session_state["compliance_manual_label"]] if st.session_state.get("compliance_manual_label") else []),
        },
        render_meta=render_compliance_meta,
        input_placeholder="e.g. Society name, ward, developer name, known RERA registration number if any",
        chat_key="compliance_chat_input",
    )

st.markdown("---")
st.caption(
    "⚠️ This tool assists research and comparison. Always verify legal, financial, "
    "and regulatory details with your society's lawyer and appointed PMC before signing anything."
)