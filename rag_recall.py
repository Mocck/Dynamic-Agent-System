"""
rag_recall.py - RAG-based transcript retrieval with embeddings + FAISS

Pipeline:
  1. Load transcripts from .transcripts/*.jsonl
  2. Split into overlapping chunks (500 chars, 50 overlap)
  3. Embed chunks with a multilingual model
  4. Store in FAISS index (persisted to disk)
  5. On recall: embed query → FAISS similarity search → return top-k chunks
"""
import json
import os
import pickle
import re
from pathlib import Path
from typing import List, Optional


class TranscriptRAG:
    """RAG system for transcript recall using embeddings + FAISS"""

    # Multilingual embedding model: top quality for retrieval tasks
    # Alternatives (uncomment to switch):
    #   "intfloat/multilingual-e5-small"          — 118MB, fast, decent
    #   "intfloat/multilingual-e5-large-instruct" — 1.1GB, best retrieval quality
    #   "BAAI/bge-m3"                             — 2.2GB, SOTA multilingual, dense+sparse
    EMBED_MODEL = "intfloat/multilingual-e5-small"

    def __init__(self, transcripts_dir: Path, index_dir: Path = None):
        self.transcripts_dir = Path(transcripts_dir)
        self.transcripts_dir.mkdir(exist_ok=True)
        self.index_dir = Path(index_dir or self.transcripts_dir / ".rag_index")
        self.index_dir.mkdir(exist_ok=True)
        self._faiss_index = None
        self._chunks = []
        self._model = None
        self._file_hashes = {}
        self._load_state()

    # ── text splitting ──────────────────────────────────────────
    def _split_text(self, text: str, chunk_size: int = 500, overlap: int = 50) -> List[str]:
        """Recursive character text splitter (no langchain dependency)"""
        separators = ["\n\n", "\n", ". ", "。", " ", ""]
        chunks = []

        def _split_recursive(t: str, seps: List[str]):
            if len(t) <= chunk_size:
                if t.strip():
                    chunks.append(t.strip())
                return
            sep = seps[0] if seps else ""
            if sep and sep in t:
                parts = t.split(sep)
                for p in parts:
                    _split_recursive(p, seps[1:] if len(seps) > 1 else [])
            else:
                # Force split by fixed size
                for i in range(0, len(t), chunk_size - overlap):
                    chunk = t[i:i + chunk_size].strip()
                    if chunk:
                        chunks.append(chunk)

        _split_recursive(text, separators)
        return chunks

    # ── embedding model (lazy load) ─────────────────────────────
    def _get_model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            print(f"[RAG] Loading embedding model: {self.EMBED_MODEL}")
            self._model = SentenceTransformer(self.EMBED_MODEL)
            # E5 models need "query: " / "passage: " prefixes
            self._use_prefix = "e5" in self.EMBED_MODEL.lower()
        return self._model, self._use_prefix

    # ── file change detection ───────────────────────────────────
    def _compute_file_hash(self, path: Path) -> str:
        import hashlib
        return hashlib.md5(path.read_bytes()).hexdigest()

    def _needs_rebuild(self) -> bool:
        """Check if any transcript changed since last index build"""
        if not self._faiss_index or not self._chunks:
            return True
        current_files = list(self.transcripts_dir.glob("*.jsonl"))
        if len(current_files) != len(self._file_hashes):
            return True
        for f in current_files:
            h = self._compute_file_hash(f)
            if self._file_hashes.get(str(f)) != h:
                return True
        return False

    # ── build / rebuild index ───────────────────────────────────
    def build_index(self, force: bool = False):
        """Build FAISS index from all transcripts"""
        if not force and not self._needs_rebuild():
            return

        import faiss
        import numpy as np

        print(f"[RAG] Building index from {self.transcripts_dir}")

        # 1. Load and chunk all transcripts
        self._chunks = []
        self._file_hashes = {}
        for f in sorted(self.transcripts_dir.glob("*.jsonl")):
            self._file_hashes[str(f)] = self._compute_file_hash(f)
            try:
                text = f.read_text(encoding='utf-8', errors='replace')
                for chunk in self._split_text(text):
                    self._chunks.append({"file": f.name, "text": chunk})
            except Exception as e:
                print(f"[RAG] Error reading {f.name}: {e}")

        if not self._chunks:
            print("[RAG] No chunks to index")
            return

        # 2. Embed all chunks
        model, use_prefix = self._get_model()
        texts = []
        for c in self._chunks:
            t = c["text"]
            if use_prefix:
                t = "passage: " + t
            texts.append(t)

        print(f"[RAG] Embedding {len(texts)} chunks...")
        embeddings = model.encode(texts, show_progress_bar=False, normalize_embeddings=True)

        # 3. Build FAISS index
        dim = embeddings.shape[1]
        self._faiss_index = faiss.IndexFlatIP(dim)  # Inner product (cosine when normalized)
        self._faiss_index.add(embeddings.astype(np.float32))

        # 4. Persist
        faiss.write_index(self._faiss_index, str(self.index_dir / "transcripts.faiss"))
        with open(self.index_dir / "chunks.pkl", "wb") as f:
            pickle.dump(self._chunks, f)
        with open(self.index_dir / "hashes.pkl", "wb") as f:
            pickle.dump(self._file_hashes, f)

        print(f"[RAG] Index built: {len(self._chunks)} chunks, dim={dim}")

    # ── load persisted index ────────────────────────────────────
    def _load_state(self):
        index_path = self.index_dir / "transcripts.faiss"
        chunks_path = self.index_dir / "chunks.pkl"
        hashes_path = self.index_dir / "hashes.pkl"
        if index_path.exists() and chunks_path.exists():
            try:
                import faiss
                self._faiss_index = faiss.read_index(str(index_path))
                with open(chunks_path, "rb") as f:
                    self._chunks = pickle.load(f)
                if hashes_path.exists():
                    with open(hashes_path, "rb") as f:
                        self._file_hashes = pickle.load(f)
                print(f"[RAG] Loaded index: {len(self._chunks)} chunks")
            except Exception as e:
                print(f"[RAG] Failed to load index: {e}")

    # ── search ──────────────────────────────────────────────────
    def search(self, query: str, top_k: int = 5, agent_filter: str = "") -> List[dict]:
        """Semantic search over transcripts"""
        import numpy as np

        self.build_index()

        if self._faiss_index is None or not self._chunks:
            return []

        # Filter by agent
        candidates = [(i, c) for i, c in enumerate(self._chunks)
                      if not agent_filter or agent_filter.lower() in c["file"].lower()]
        if not candidates:
            return []

        indices = [i for i, _ in candidates]
        sub_chunks = [c for _, c in candidates]

        # Embed query
        model, use_prefix = self._get_model()
        q = ("query: " if use_prefix else "") + query
        q_emb = model.encode([q], normalize_embeddings=True).astype(np.float32)

        # Search in sub-index or full index
        if len(indices) == len(self._chunks):
            D, I = self._faiss_index.search(q_emb, min(top_k, len(self._chunks)))
            results = []
            for score, idx in zip(D[0], I[0]):
                if idx >= 0 and idx < len(self._chunks):
                    c = self._chunks[idx]
                    if not agent_filter or agent_filter.lower() in c["file"].lower():
                        results.append({
                            "file": c["file"],
                            "content": c["text"][:1200],
                            "score": round(float(score), 4)
                        })
                    if len(results) >= top_k:
                        break
        else:
            # Sub-index: extract vectors and build temporary index
            full_vectors = self._faiss_index.reconstruct_n(0, self._faiss_index.ntotal)
            sub_vectors = full_vectors[indices]
            dim = sub_vectors.shape[1]
            tmp_index = __import__('faiss').IndexFlatIP(dim)
            tmp_index.add(sub_vectors)
            D, I = tmp_index.search(q_emb, min(top_k, len(indices)))
            results = []
            for score, idx in zip(D[0], I[0]):
                if 0 <= idx < len(candidates):
                    c = candidates[idx][1]
                    results.append({
                        "file": c["file"],
                        "content": c["text"][:1200],
                        "score": round(float(score), 4)
                    })
                if len(results) >= top_k:
                    break

        return [r for r in results if r["score"] > 0.01]

    # ── fallback: keyword search ────────────────────────────────
    def keyword_search(self, query: str, top_k: int = 5, agent_filter: str = "") -> List[dict]:
        """Fallback when embeddings unavailable"""
        self.build_index()
        query_words = set(query.lower().split())
        scored = []
        for c in self._chunks:
            if agent_filter and agent_filter.lower() not in c["file"].lower():
                continue
            score = sum(1 for w in query_words if w in c["text"].lower())
            if score > 0:
                scored.append((score, c))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [{"file": c["file"], "content": c["text"][:1200], "score": float(s)} 
                for s, c in scored[:top_k]]


# ── global singleton ────────────────────────────────────────────
_rag_instance: Optional[TranscriptRAG] = None


def get_rag(transcripts_dir: Path) -> TranscriptRAG:
    global _rag_instance
    if _rag_instance is None:
        _rag_instance = TranscriptRAG(transcripts_dir)
    return _rag_instance


def rag_recall(transcripts_dir: Path, query: str, top_k: int = 5,
               agent_name: str = "", limit: int = 3000) -> str:
    """Main entry: RAG-based transcript recall"""
    try:
        rag = get_rag(transcripts_dir)
        results = rag.search(query, top_k=top_k, agent_filter=agent_name)

        # Fallback to keyword if no results from embedding
        if not results:
            results = rag.keyword_search(query, top_k=top_k, agent_filter=agent_name)

        if not results:
            return "No relevant content found in transcripts."

        lines = []
        for r in results:
            lines.append(f"[{r['file']}] score={r['score']:.3f}\n{r['content']}")
        return "\n\n---\n\n".join(lines)[:limit]

    except ImportError as e:
        # No sentence-transformers/faiss installed — fallback to simple keyword
        print(f"[RAG] Dependencies missing ({e}), using keyword fallback")
        return _keyword_fallback(transcripts_dir, query, top_k, agent_name, limit)


def _keyword_fallback(transcripts_dir: Path, query: str, top_k: int,
                      agent_name: str, limit: int) -> str:
    """Simple keyword search when RAG deps unavailable"""
    query_words = set(query.lower().split())
    transcripts = sorted(transcripts_dir.glob("*.jsonl"), reverse=True)
    if agent_name:
        transcripts = [t for t in transcripts if agent_name in t.stem]
    if not transcripts:
        return "No transcripts found."

    scored = []
    for tp in transcripts[:10]:
        try:
            text = tp.read_text(encoding='utf-8', errors='replace')
            score = sum(1 for w in query_words if w in text.lower())
            if score > 0:
                # Return relevant window around matches
                for w in query_words:
                    idx = text.lower().find(w)
                    if idx >= 0:
                        start = max(0, idx - 250)
                        end = min(len(text), idx + 250)
                        snippet = text[start:end]
                        scored.append((score, tp.name, snippet))
                        break
        except Exception:
            pass

    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored:
        return "No matching content found."

    lines = []
    for s, name, snippet in scored[:top_k]:
        lines.append(f"--- {name} (score={s}) ---\n{snippet}")
    return "\n\n".join(lines)[:limit]
