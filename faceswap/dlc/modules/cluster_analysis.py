import numpy as np
from typing import Any

# Local modification (VirtualLive): upstream imports sklearn.cluster.KMeans at
# module import time, but scikit-learn is not part of the VirtualLive runtime
# (it is only needed for multi-face mapping, which VirtualLive does not expose).
# Import it lazily so the rest of the DLC pipeline loads without sklearn.
try:  # pragma: no cover - optional dependency
    from sklearn.cluster import KMeans
except Exception:  # noqa: BLE001
    KMeans = None  # type: ignore[assignment]


def _require_kmeans():
    if KMeans is None:
        raise RuntimeError(
            "scikit-learn is required for face mapping (find_cluster_centroids)"
        )
    return KMeans


def find_cluster_centroids(embeddings, max_k=10) -> Any:
    n_samples = len(embeddings)
    if n_samples == 0:
        raise ValueError("embeddings must not be empty")
    if max_k < 1:
        raise ValueError("max_k must be at least 1")

    km = _require_kmeans()
    max_k = min(max_k, n_samples)
    if max_k == 1:
        kmeans = km(n_clusters=1, random_state=0)
        kmeans.fit(embeddings)
        return kmeans.cluster_centers_

    inertia = []
    cluster_centroids = []
    K = range(1, max_k+1)

    for k in K:
        kmeans = km(n_clusters=k, random_state=0)
        kmeans.fit(embeddings)
        inertia.append(kmeans.inertia_)
        cluster_centroids.append({"k": k, "centroids": kmeans.cluster_centers_})

    diffs = [inertia[i] - inertia[i+1] for i in range(len(inertia)-1)]
    optimal_centroids = cluster_centroids[diffs.index(max(diffs)) + 1]['centroids']

    return optimal_centroids

def find_closest_centroid(centroids: list, normed_face_embedding) -> list:
    try:
        centroids = np.array(centroids)
        normed_face_embedding = np.array(normed_face_embedding)
        similarities = np.dot(centroids, normed_face_embedding)
        closest_centroid_index = np.argmax(similarities)
        
        return closest_centroid_index, centroids[closest_centroid_index]
    except ValueError:
        return None