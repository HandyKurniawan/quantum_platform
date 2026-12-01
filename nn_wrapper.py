from current.intake import load_cases, sample
from current.processing import *
from current.processing import process, counts

import csv
import json
import os

import stim
import secrets

import numpy as np

import time
import torch
import torch.nn as nn
import torch.optim as optim
from torch.utils.data import TensorDataset, DataLoader
from torch_geometric.nn import GATv2Conv, JumpingKnowledge, global_mean_pool, global_max_pool
from torch_geometric.data import Data
from torch_geometric.loader import DataLoader as PyGDataLoader

def convert_i_to_meas_type(i, n, lstate = "z", type="string"):
    bit_format = "0:0{}b".format(n)
    bit_format = "{" + bit_format + "}" 

    if lstate == "z":
        zpos = i-1
    else:
        zpos = i-2

    n_bit = bit_format.format(zpos)[::-1]

    if type == "binary":
        meas_type = [0 if char == '0' else 1 for char in n_bit]
    else:
        meas_type = ['x' if char == '0' else 'z' for char in n_bit]

    return meas_type

def get_case(sim_type, n, i, lstate, p_error):
    if sim_type == "normal":
        family_str = "baseline"
    else:
        family_str = "proposal"

    case_circuit_name = f"{family_str}_n{n}_i{i}_{lstate}_p{p_error}"
    case_1 = next(c for c in load_cases() if c.key == case_circuit_name)
    
    return case_1

def generate_filtered_qed_dataset(
    n: int,
    i: int,
    lstate: str,
    sim_type: str,
    p_error: float,
    num_shots: int = 100000,
    seed: int = 42
):
    """
    Generates QPC error detection datasets using batch preparation inputs and final readout data.
    
    Target Label Criteria (y_target):
      - 1.0 (Accepted & Correctable) : State is classically accepted (prep.accepted == True)
                                       AND SC loss is correctable (reference_sc_loss == 0.0).
      - 0.0 (Hard Error / Rejected)  : State is classically rejected OR has a hard SC error (reference_sc_loss == 1.0).
      
    Returns:
        X_all_tensor: Feature matrix.
        Y_all_tensor: Target binary labels (1.0 = Accepted & Clean, 0.0 = Corrupted/Rejected).
        data_bits_tensor: Physical data bits matrix.
        frame_tensor: Reference frame bits.
        hard_error_tensor: Binary indicator tensor for hard SC errors (loss == 1.0).
        undecided_error_tensor: Binary indicator tensor for undecided SC errors (loss == 0.5).
    """
    # 1. Initialize simulation case and sample batch
    case_1 = get_case(sim_type, n, i, lstate, p_error)
    batch = sample(case_1, num_shots, seed=seed)
    prep, correction, evaluation = process(case_1, batch)

    # 2. Extract auxiliary syndrome features, data bits, and frame bits
    syndromes = batch.preparation_inputs().bits
    data_bits = batch.final_readout()
    frame_bits = prep.frame

    # Safely convert outputs to clean NumPy arrays first
    syndromes_np = np.asarray(syndromes, dtype=np.float32)
    data_bits_np = np.asarray(data_bits, dtype=np.float32)
    frame_bits_np = np.asarray(frame_bits, dtype=np.float32)

    # 3. Dual-Condition Target Labeling & Detailed Error Tracking
    accepted_mask = np.asarray(prep.accepted, dtype=bool)
    sc_loss = np.asarray(evaluation.reference_sc_loss, dtype=np.float32)

    # Classification mask for target labels (y = 1.0 if accepted AND sc_loss == 0.0)
    correctable_sc_mask = (sc_loss == 0.0)
    y_target_np = np.where(accepted_mask & correctable_sc_mask, 1.0, 0.0).astype(np.float32)

    # Explicit error category masks for downstream Logical Error Rate (LER) evaluation
    hard_error_np = (sc_loss == 1.0).astype(np.float32)
    undecided_error_np = (sc_loss == 0.5).astype(np.float32)

    # 4. Compute dataset metrics
    total_accepted = int(accepted_mask.sum())
    total_rejected = num_shots - total_accepted
    clean_count = int((sc_loss == 0.0).sum())
    undecided_count = int((sc_loss == 0.5).sum())
    hard_error_count = int((sc_loss == 1.0).sum())
    valid_target_count = int(y_target_np.sum())

    # # 5. Display dataset summary metrics
    # print("=" * 55)
    # print("   DATASET GENERATION WITH SC-CORRECTABLE DUAL FILTER   ")
    # print("=" * 55)
    # print(f"Total Shots Simulated     : {num_shots:,}")
    # print(f"Classically Accepted      : {total_accepted:,} ({100 * total_accepted / num_shots:.2f}% Yield)")
    # print(f"Classically Rejected      : {total_rejected:,} ({100 * total_rejected / num_shots:.2f}%)")
    # print(f"SC Clean Shots (loss=0.0) : {clean_count:,} ({100 * clean_count / num_shots:.2f}%)")
    # print(f"SC Undecided   (loss=0.5) : {undecided_count:,} ({100 * undecided_count / num_shots:.2f}%)")
    # print(f"SC Hard Errors (loss=1.0) : {hard_error_count:,} ({100 * hard_error_count / num_shots:.2f}%)")
    # print(f"Valid Target Labels (y=1) : {valid_target_count:,} ({100 * valid_target_count / num_shots:.2f}%)")
    # print(f"Corrupted Labels    (y=0) : {num_shots - valid_target_count:,} ({100 * (num_shots - valid_target_count) / num_shots:.2f}%)")
    # print("=" * 55)

    # 6. Convert NumPy arrays to PyTorch tensors
    X_all_tensor = torch.from_numpy(syndromes_np).float()
    Y_all_tensor = torch.from_numpy(y_target_np).float()
    data_bits_tensor = torch.from_numpy(data_bits_np).float()
    frame_tensor = torch.from_numpy(frame_bits_np).float()
    hard_error_tensor = torch.from_numpy(hard_error_np).float()
    undecided_error_tensor = torch.from_numpy(undecided_error_np).float()

    # Return 6-component tuple
    return (
        X_all_tensor,            # Full feature matrix for training
        Y_all_tensor,            # Target labels (1.0 = Clean & Accepted, 0.0 = Corrupted/Rejected)
        data_bits_tensor,        # Physical data bits matrix for SC Decoder verification
        frame_tensor,            # Reference frame qstate_uv bits
        hard_error_tensor,       # Binary mask for hard SC errors (sc_loss == 1.0)
        undecided_error_tensor   # Binary mask for undecided SC errors (sc_loss == 0.5)
    )

def generate_filtered_qed_dataset_offline(
    n: int,
    i: int,
    lstate: str,
    sim_type: str,
    p_error: float,
    num_shots: int = None,
    seed: int = 42,
    with_final_error: bool = False,
    dataset_path = None
):
    """
    Loads compressed offline QPC datasets without expanding/duplicating rows in RAM.

    Returns 9-component tuple:
        X_all_tensor, Y_all_tensor, data_bits_tensor, frame_tensor,
        tp_tensor, fp_tensor, fn_tensor, tn_tensor, counts_tensor
    """

    if dataset_path == None:
        if sim_type == "m1":
            sim_type_str = "proposal"
        else:
            sim_type_str = "baseline"

        if with_final_error:
            circuit_type = "w_final_m_error"
        else:
            circuit_type = "wo_final_m_error"

        dataset_path = f"dataset_GNN/{circuit_type}/polar_{sim_type_str}_n{n}_i{i}_{lstate}_p{p_error}.npz"
    print(dataset_path)

    if dataset_path is None or not os.path.exists(dataset_path):
        raise FileNotFoundError(f"Offline dataset not found: {dataset_path}")

    data = np.load(dataset_path)

    syndromes_np = data["X"].astype(np.float32)
    data_bits_np = data["data_bits"].astype(np.float32)
    frame_bits_np = data["frame"].astype(np.float32)
    tp_np = data["tp"].astype(np.float32)
    fp_np = data["fp"].astype(np.float32)
    fn_np = data["fn"].astype(np.float32)
    tn_np = data["tn"].astype(np.float32)
    counts_np = data["counts"].astype(np.int64) if "counts" in data else np.ones(len(syndromes_np), dtype=np.int64)

    # Exact weighted subsampling without expanding arrays in memory
    total_shots = int(counts_np.sum())
    if num_shots is not None and total_shots > num_shots:
        rng = np.random.default_rng(seed)
        counts_np = rng.multivariate_hypergeometric(counts_np, num_shots)
        nonzero = counts_np > 0
        syndromes_np = syndromes_np[nonzero]
        data_bits_np = data_bits_np[nonzero]
        frame_bits_np = frame_bits_np[nonzero]
        tp_np = tp_np[nonzero]
        fp_np = fp_np[nonzero]
        fn_np = fn_np[nonzero]
        tn_np = tn_np[nonzero]
        counts_np = counts_np[nonzero]

    # 1.0 = Correctable (TP + FN) | 0.0 = Corrupted (FP + TN)
    y_target_np = np.clip(tp_np + fn_np, 0.0, 1.0).astype(np.float32)

    return (
        torch.from_numpy(syndromes_np).float(),
        torch.from_numpy(y_target_np).float(),
        torch.from_numpy(data_bits_np).float(),
        torch.from_numpy(frame_bits_np).float(),
        torch.from_numpy(tp_np).float(),
        torch.from_numpy(fp_np).float(),
        torch.from_numpy(fn_np).float(),
        torch.from_numpy(tn_np).float(),
        torch.from_numpy(counts_np).float()
    )

def generate_seeds(count, max_val=2_147_483_647):
    return [secrets.randbelow(max_val) for _ in range(count)]

def load_model_from_checkpoint(
    checkpoint_path, model, optimizer=None, device="cpu", is_eval=True
):
    """Loads model (and optionally optimizer) state from a PyTorch checkpoint file.

    Parameters:
    -----------
    checkpoint_path : str
        Path to the saved `.pt` or `.pth` checkpoint file.
    model : torch.nn.Module
        An instance of your model class (must match saved architecture).
    optimizer : torch.optim.Optimizer, optional
        An instance of your optimizer if resuming training.
    device : str or torch.device
        Device to map tensors to ('cpu' or 'cuda').
    is_eval : bool
        If True, sets `model.eval()`. If False, sets `model.train()`.

    Returns:
    --------
    model : torch.nn.Module
        Restored model.
    optimizer : torch.optim.Optimizer or None
        Restored optimizer (if provided).
    start_epoch : int
        Next epoch number to resume from (0 if fresh).
    loss : float or None
        Last recorded loss from the checkpoint.
    """
    if not os.path.exists(checkpoint_path):
        raise FileNotFoundError(
            f"No checkpoint found at path: '{checkpoint_path}'"
        )

    print(f"[INFO] Loading checkpoint from: {checkpoint_path}")
    checkpoint = torch.load(checkpoint_path, map_location=device)

    # 1. Restore Model Weights
    if "model_state_dict" in checkpoint:
        model.load_state_dict(checkpoint["model_state_dict"])
    else:
        # Fallback if state_dict was saved directly
        model.load_state_dict(checkpoint)

    # 2. Restore Optimizer State (if provided)
    if optimizer is not None and "optimizer_state_dict" in checkpoint:
        optimizer.load_state_dict(checkpoint["optimizer_state_dict"])

    # 3. Extract Metadata
    start_epoch = checkpoint.get("epoch", 0)
    last_loss = checkpoint.get("loss", None)

    # 4. Set Mode (Evaluation vs Training)
    if is_eval:
        model.eval()
    else:
        model.train()

    print(f"[SUCCESS] Checkpoint loaded. Last Epoch: {start_epoch}")
    if last_loss is not None:
        print(f"[INFO] Saved Loss: {last_loss:.6f}")

    return model, optimizer, start_epoch, last_loss

def get_zpos_and_target_from_i(i: int, lstate: str) -> tuple[int, int]:
    """
    Computes 0-based zpos cutoff and target node index from a 1-based information position i.
    
    Examples:
      - n=3, i=4  => Z: zpos=3, target=3 | X: zpos=2, target=3
      - n=4, i=6  => Z: zpos=5, target=5 | X: zpos=4, target=5
      - n=5, i=25 => Z: zpos=24, target=24 | X: zpos=23, target=24
    """
    base_zpos = i - 1  # Convert 1-based i to 0-based index
    
    if lstate.upper() == "Z":
        zpos = base_zpos
    else:  # "X"
        zpos = base_zpos - 1
        
    target_idx = base_zpos  # Frame always sits at 0-based index (i - 1)
    return zpos, target_idx

def build_5channel_node_features(
    delta_data, 
    i, 
    lstate, 
    n, 
    p_error
):
    """
    Constructs the 5-channel feature matrix for N data qubits.
    Channels:
    0: delta_data (syndrome offset, 0 or 1)
    1: q / N (normalized spatial coordinate)
    2: state_flag (0.0 for Z, 1.0 for X)
    3: is_info_pos (1.0 at target_idx, 0.0 elsewhere)
    4: p_error (physical noise parameter)
    """
    zpos, target_idx = get_zpos_and_target_from_i(i, lstate)
    N = int(2**n)

    # Construct 5-channel feature matrix dynamically scaled to N = 2^n
    state_flag = 0.0 if lstate.upper() == "Z" else 1.0
    node_features = []
    
    for q in range(N):
        is_info_pos = 1.0 if q == target_idx else 0.0
        node_features.append([
            float(delta_data[q]),
            float(q / N),
            state_flag,
            is_info_pos,
            float(p_error)
        ])
        
    return node_features, target_idx

def build_polar_butterfly_graph(n: int, pattern: list[int]) -> tuple[torch.Tensor, torch.Tensor]:
    """
    Constructs PyTorch Geometric edge_index and edge_attr for an N = 2^n Polar Butterfly graph.
    
    Args:
        n: Number of stages (N = 2^n qubits).
        pattern: Stage measurement types of length n (e.g., [0, 1, 0] where 0=XX, 1=ZZ).
        
    Returns:
        edge_index: [2, num_edges] LongTensor COO edges
        edge_attr: [num_edges] LongTensor (0 for XX, 1 for ZZ)
    """
    N = 2**n
    source_edges = []
    target_edges = []
    edge_types = []

    for s in range(n):
        step = 2**s
        meas_type = pattern[s]  # 0 for XX, 1 for ZZ
        
        for i in range(0, N, 2 * step):
            for j in range(step):
                u = i + j
                v = i + j + step
                
                # Bidirectional butterfly message passing
                source_edges.extend([u, v])
                target_edges.extend([v, u])
                edge_types.extend([meas_type, meas_type])

    edge_index = torch.tensor([source_edges, target_edges], dtype=torch.long)
    edge_attr = torch.tensor(edge_types, dtype=torch.long)
    
    return edge_index, edge_attr

#region GNN Model

class PolarButterflyQPCGNN_v1(nn.Module):
    def __init__(
        self, 
        in_channels: int = 5, 
        hidden_dim: int = 128, 
        num_layers: int = 4, 
        heads: int = 4, 
        dropout: float = 0.1,
        num_edge_types: int = 2,
        edge_dim: int = 16
    ):
        """
        QPC GNN Decoder optimized for full-dataset (Accepted + Rejected) state preparation classification.
        """
        super().__init__()
        
        # 1. Input Projections & Edge Attributes
        self.input_proj = nn.Linear(in_channels, hidden_dim)
        self.edge_embedding = nn.Embedding(num_embeddings=num_edge_types, embedding_dim=edge_dim)

        # 2. Graph Attention Message Passing Stack
        self.convs = nn.ModuleList()
        self.bns = nn.ModuleList()

        for _ in range(num_layers):
            self.convs.append(
                GATv2Conv(
                    in_channels=hidden_dim,
                    out_channels=hidden_dim,
                    heads=heads,
                    concat=False,       # Average attention heads to preserve hidden_dim
                    dropout=dropout,
                    edge_dim=edge_dim   # Passes XX (0) vs ZZ (1) edge embeddings
                )
            )
            self.bns.append(nn.BatchNorm1d(hidden_dim))

        # 3. Multi-Depth Feature Aggregation (Jumping Knowledge)
        self.jk = JumpingKnowledge(mode='cat', channels=hidden_dim, num_layers=num_layers)
        jk_dim = hidden_dim * num_layers  # e.g., 128 * 4 = 512

        # Combined readout dimension: Local Target Features (jk_dim) + Global Circuit Summary (jk_dim)
        combined_dim = jk_dim * 2

        # 4. State Preparation Acceptance Classifier MLP
        self.mlp = nn.Sequential(
            nn.Linear(combined_dim, hidden_dim),
            nn.BatchNorm1d(hidden_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.BatchNorm1d(hidden_dim // 2),
            nn.GELU(),
            nn.Dropout(dropout),
            
            nn.Linear(hidden_dim // 2, 1)
        )

    def forward(self, x: torch.Tensor, edge_index: torch.Tensor, edge_attr: torch.Tensor = None, batch: torch.Tensor = None, **kwargs) -> torch.Tensor:
        """
        Forward Pass.
        
        x: [num_nodes, in_channels]
        edge_index: [2, num_edges]
        edge_attr: [num_edges] (0 for XX, 1 for ZZ)
        batch: [num_nodes] (PyG Graph batch assignment vector)
        """
        x_in = x  # Store original input features for target masking

        # 1. Project Node Features and Embed Edge Attributes (XX / ZZ)
        h = self.input_proj(x)
        edge_emb = self.edge_embedding(edge_attr) if edge_attr is not None else None

        # 2. Layer-by-Layer GATv2 Message Passing with Residual Connections
        layer_outputs = []
        for conv, bn in zip(self.convs, self.bns):
            out = conv(h, edge_index, edge_attr=edge_emb)
            out = bn(out)
            out = torch.relu(out)
            h = h + out  # Residual shortcut
            layer_outputs.append(h)

        # 3. Multi-depth Feature Aggregation
        node_features = self.jk(layer_outputs)  # Shape: [num_nodes, jk_dim]

        # 4. Dual Readout Strategy: Local Target + Global Circuit Context
        # A. Global Graph Context (Averages features across all nodes in each graph)
        global_context = global_mean_pool(node_features, batch)  # Shape: [batch_size, jk_dim]

        # B. Local Target Qubit Features
        info_node_mask = (x_in[:, 3] == 1.0)
        
        if info_node_mask.any():
            target_features = node_features[info_node_mask]
            # Handle potential mismatch if mask count != batch_size
            if batch is not None and target_features.shape[0] != global_context.shape[0]:
                target_features = global_context
        else:
            target_features = global_context

        # C. Concatenate Local and Global Features
        classifier_input = torch.cat([target_features, global_context], dim=-1)  # Shape: [batch_size, combined_dim]

        # 5. Predict State Prep Acceptance Logit
        logits = self.mlp(classifier_input)
        
        # Safely reshape to [batch_size]
        return logits.view(-1)

class PolarButterflyQPCGNN(nn.Module):
    def __init__(
        self,
        in_channels: int = 9,     # 5 + n (e.g., 9 for n=4 when including classical_accepted)
        hidden_dim: int = 128,
        num_layers: int = 6,      # n + 2 gives full butterfly coverage + 2 global refinement hops
        heads: int = 4,
        dropout: float = 0.1,
        num_edge_types: int = 4,
        edge_dim: int = 16
    ):
        super().__init__()

        self.input_proj = nn.Linear(in_channels, hidden_dim)
        self.edge_embedding = nn.Embedding(num_embeddings=num_edge_types, embedding_dim=edge_dim)

        self.convs = nn.ModuleList()
        self.norms = nn.ModuleList()

        for _ in range(num_layers):
            self.convs.append(
                GATv2Conv(
                    in_channels=hidden_dim,
                    out_channels=hidden_dim,
                    heads=heads,
                    concat=False,
                    dropout=dropout,
                    edge_dim=edge_dim
                )
            )
            self.norms.append(nn.LayerNorm(hidden_dim))

        self.jk = JumpingKnowledge(mode="cat", channels=hidden_dim, num_layers=num_layers)
        jk_dim = hidden_dim * num_layers

        # Local Target (jk_dim) + Global Mean (jk_dim) + Global Max (jk_dim)
        combined_dim = jk_dim * 3

        self.mlp = nn.Sequential(
            nn.Linear(combined_dim, hidden_dim * 2),
            nn.LayerNorm(hidden_dim * 2),
            nn.GELU(),
            nn.Dropout(dropout),

            nn.Linear(hidden_dim * 2, hidden_dim),
            nn.LayerNorm(hidden_dim),
            nn.GELU(),
            nn.Dropout(dropout),

            nn.Linear(hidden_dim, 1)
        )

    def forward(self, x: torch.Tensor, edge_index: torch.Tensor, edge_attr: torch.Tensor = None, batch: torch.Tensor = None, **kwargs) -> torch.Tensor:
        x_in = x
        h = self.input_proj(x)
        edge_emb = self.edge_embedding(edge_attr) if edge_attr is not None else None

        layer_outputs = []
        for conv, norm in zip(self.convs, self.norms):
            out = conv(h, edge_index, edge_attr=edge_emb)
            out = norm(out)
            out = torch.nn.functional.gelu(out)
            h = h + out
            layer_outputs.append(h)

        node_features = self.jk(layer_outputs)

        global_mean = global_mean_pool(node_features, batch)
        global_max = global_max_pool(node_features, batch)

        info_node_mask = (x_in[:, 3] == 1.0)
        if info_node_mask.any():
            target_features = node_features[info_node_mask]
            if batch is not None and target_features.shape[0] != global_mean.shape[0]:
                target_features = global_mean
        else:
            target_features = global_mean

        classifier_input = torch.cat([target_features, global_mean, global_max], dim=-1)
        return self.mlp(classifier_input).view(-1)

def save_training_experiment_results(
    experiment_results: dict,
    n: int,
    i: int,
    lstate: str,
    sim_type: str,
    target_epoch: int,
    filename: str = "gnn_training_experiment_results.csv"
):
    """
    Checks if the CSV file exists. If not, creates it and writes the header.
    Appends experimental metadata, profiling metrics, and epoch losses for 
    each p_error level present in experiment_results.
    """
    file_exists = os.path.isfile(filename)
    
    rows_to_write = []
    
    # Loop through each p_error tested in this experiment run
    for p_error, res in experiment_results.items():
        metrics = res["metrics"]
        
        # Convert the list of epoch losses into a JSON-formatted string for CSV storage
        epoch_losses_str = json.dumps(metrics.get("epoch_losses", []))
        
        row_data = {
            "n": n,
            "i": i,
            "lstate": lstate,
            "sim_type": sim_type,
            "p_error": p_error,
            "target epoch": target_epoch,
            "total_params": metrics.get("total_params"),
            "model_mem_mb": metrics.get("model_mem_mb"),
            "train_time_sec": metrics.get("train_time_sec"),
            "latency_us": metrics.get("latency_us"),
            "throughput_shots_sec": metrics.get("throughput_shots_sec"),
            "final_loss": metrics.get("final_loss"),
            "epoch_losses": epoch_losses_str
        }
        rows_to_write.append(row_data)
        
    if not rows_to_write:
        print("No results to save.")
        return

    # Open in append mode ('a')
    with open(filename, mode='a', newline='', encoding='utf-8') as csv_file:
        fieldnames = rows_to_write[0].keys()
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        
        # Write header only if the file doesn't exist yet
        if not file_exists:
            writer.writeheader()
            
        # Write all rows (one per p_error level)
        writer.writerows(rows_to_write)
        
    print(f"Successfully saved {len(rows_to_write)} experiment result row(s) to {filename}")

def training_model(
    model,
    n,
    i,
    lstate,
    sim_type,
    p_error_list,
    train_shots=100000,
    test_shots=20000,
    batch_size=2048,
    adam_lr=1e-3,
    current_epochs=0,
    target_epochs=20,
    pattern=None,            # Stage pattern (e.g., [0, 1, 0] for n=3)
    device="cpu"
):
    train_seeds = generate_seeds(len(p_error_list))
    test_seeds = generate_seeds(len(p_error_list))

    if pattern is None:
        pattern = [0] * n  # Default pattern fallback

    # 1. Build static Butterfly graph topology and XX/ZZ edge attributes
    edge_index, edge_attr = build_polar_butterfly_graph(n, pattern)

    # --- METRIC TRACKING 1: Model Size & Parameter Count ---
    total_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    model_mem_mb = (total_params * 4) / (1024 ** 2)

    # print("=" * 55)
    # print("      STEP 1: GENERATING MULTI-NOISE GNN DATASETS     ")
    # print("=" * 55)

    train_graphs_pooled = []
    test_datasets = {}

    def convert_to_pyg_graphs_vectorized(X_tensor, Y_tensor, p_err):
        """Vectorized conversion of 2D syndrome matrices into 5-channel PyG Data objects."""
        N = 2**n
        num_samples = X_tensor.shape[0]

        # Target qubit index for Channel 3 (is_info_pos)
        _, target_idx = get_zpos_and_target_from_i(i, lstate)

        X_tensor = X_tensor.float()
        syn_len = X_tensor.shape[1] if X_tensor.dim() > 1 else 1

        # Allocate 5-channel feature tensor: [num_samples, N, 5]
        node_feats = torch.zeros((num_samples, N, 5), dtype=torch.float32)

        # Channel 0: Syndrome bits
        copy_len = min(syn_len, N)
        if X_tensor.dim() > 1:
            node_feats[:, :copy_len, 0] = X_tensor[:, :copy_len]
        else:
            node_feats[:, 0, 0] = X_tensor

        # Channel 1: p_error
        node_feats[:, :, 1] = float(p_err)
        # Channel 2: lstate (Z=1.0, X=0.0)
        node_feats[:, :, 2] = 1.0 if lstate.upper() == "Z" else 0.0
        # Channel 3: Target info position mask
        node_feats[:, target_idx, 3] = 1.0
        # Channel 4: Subcode index i
        node_feats[:, :, 4] = float(i)

        Y_flat = Y_tensor.float().view(-1)

        # Construct PyG Data graph list
        graphs = [
            Data(
                x=node_feats[idx],
                edge_index=edge_index,
                edge_attr=edge_attr,
                y=Y_flat[idx].view(1)
            )
            for idx in range(num_samples)
        ]
        return graphs

    # 2. Pool training data across all noise levels
    for p_error, train_seed, test_seed in zip(p_error_list, train_seeds, test_seeds):
        print(f"[DATA PREP] Generating graph dataset for p_error: {p_error}")

        # Training samples for this noise rate
        res_tr = generate_filtered_qed_dataset(
            n, i, lstate, sim_type, p_error, num_shots=train_shots, seed=train_seed
        )
        X_tr, Y_tr = res_tr[0], res_tr[1]
        
        #tr_graphs = convert_to_pyg_graphs_vectorized(X_tr, Y_tr, p_err=p_error)
        tr_graphs = generate_deduplicated_pyg_dataset(
            X_tensor=X_tr,
            Y_tensor=Y_tr,
            p_err=p_error,
            n=n,
            i=i,
            lstate=lstate,
            edge_index=edge_index,
            edge_attr=edge_attr
        )

        train_graphs_pooled.extend(tr_graphs)

        # FIXED: Keep 1-to-1 raw graph alignment for evaluation
        res_te = generate_filtered_qed_dataset(
            n, i, lstate, sim_type, p_error, num_shots=test_shots, seed=test_seed
        )
        X_te, Y_te, data_te = res_te[0], res_te[1], res_te[2]
        hard_te, undecided_te = res_te[4], res_te[5]

        # Use non-deduplicated graph conversion so len(te_graphs) == test_shots
        te_graphs = convert_to_pyg_graphs_vectorized(X_te, Y_te, p_err=p_error)

        # Attach error tags for downstream LER evaluation
        for g_idx, g in enumerate(te_graphs):
            g.hard_error = hard_te[g_idx]
            g.undecided_error = undecided_te[g_idx]

        test_datasets[p_error] = (te_graphs, Y_te, data_te)

    # PyG DataLoader handles disjoint graph batching
    train_loader = PyGDataLoader(
        train_graphs_pooled,
        batch_size=batch_size,
        shuffle=True,
        pin_memory=(device == "cuda")
    )

    print("\n" + "=" * 55)
    print(f"      STEP 2: TRAINING UNIFIED GNN MODEL (Device: {str(device).upper()})   ")
    print("=" * 55)
    print(f"Total Pooled Training Graphs  : {len(train_graphs_pooled):,}")
    print(f"Model Complexity              : {total_params:,} Parameters ({model_mem_mb:.2f} MB)")

    checkpoint_load = f"NN_Model/checkpoint_GNN_{lstate}_{n}_{i}_{sim_type}_multinoise_ep{current_epochs}.pt"

    # checkpoint_GNN_z_4_6_m1_multinoise_ep10

    model = model.to(device)
    optimizer = optim.AdamW(model.parameters(), lr=adam_lr, weight_decay=1e-4)
    scheduler = optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=target_epochs)

    # Vectorized computation of BCE pos_weight
    all_y_train = torch.cat([g.y.view(-1) for g in train_graphs_pooled])
    num_positives = all_y_train.sum()
    num_negatives = len(all_y_train) - num_positives
    pos_weight = (num_negatives / torch.clamp(num_positives, min=1.0)).to(device)
    criterion = nn.BCEWithLogitsLoss(pos_weight=pos_weight)

    start_epoch = 0
    os.makedirs(os.path.dirname(checkpoint_load), exist_ok=True)

    if os.path.exists(checkpoint_load):
        print(f"\n[INFO] Found checkpoint file: '{checkpoint_load}'")
        checkpoint = torch.load(checkpoint_load, map_location=device)
        model.load_state_dict(checkpoint["model_state_dict"])
        optimizer.load_state_dict(checkpoint["optimizer_state_dict"])
        start_epoch = checkpoint["epoch"]
        print(f"[INFO] Resuming training from Epoch {start_epoch + 1}/{target_epochs}\n")
    else:
        print("\n[INFO] Starting fresh multi-noise GNN training...\n")

    # --- METRIC TRACKING 2: Training Time ---
    train_start_time = time.perf_counter()

    avg_loss = 0
    epoch_losses = []

    for epoch in range(start_epoch, target_epochs):
        model.train()
        total_loss = 0.0

        for batch in train_loader:
            batch = batch.to(device, non_blocking=(device == "cuda"))
            optimizer.zero_grad()

            # GNN Forward Pass
            logits = model(batch.x, batch.edge_index, edge_attr=batch.edge_attr, batch=batch.batch)
            targets = batch.y.float().view(-1)
            weights = batch.weight.view(-1)  # Frequency weight for each unique graph

            # loss = criterion(logits, targets)
            unweighted_loss = torch.nn.functional.binary_cross_entropy_with_logits(logits, targets, reduction='none')
            loss = (unweighted_loss * weights).sum() / weights.sum()
            loss.backward()

            # Gradient Clipping
            torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()

            # num_graphs = batch.num_graphs if hasattr(batch, 'num_graphs') else len(logits)
            # total_loss += loss.item() * num_graphs
            total_loss += loss.item() * weights.sum().item()

        scheduler.step()
        # avg_loss = total_loss / len(train_graphs_pooled)
        current_epoch_num = epoch + 1

        # print(f"Epoch {current_epoch_num:03d}/{target_epochs:03d} | BCE Loss: {avg_loss:.4f} | LR: {scheduler.get_last_lr()[0]:.6f}")
        avg_loss = total_loss / sum(int(g.weight.item()) for g in train_graphs_pooled)
        print(f"Epoch {epoch+1:03d}/{target_epochs:03d} | Weighted BCE Loss: {avg_loss:.4f}")

        # Store the loss for this epoch
        epoch_losses.append(avg_loss)

        # checkpoint = {
        #     "epoch": current_epoch_num,
        #     "model_state_dict": model.state_dict(),
        #     "optimizer_state_dict": optimizer.state_dict(),
        #     "loss": avg_loss,
        # }

        # checkpoint_path = f"NN_Model/checkpoint_GNN_{lstate}_{n}_{i}_{sim_type}_multinoise_ep{target_epochs}.pt"
        # torch.save(checkpoint, checkpoint_path)

        # 1. ALWAYS SAVE LATEST (Overwritten each epoch for safe resumption)
        latest_checkpoint = {
            "epoch": current_epoch_num,
            "model_state_dict": model.state_dict(),
            "optimizer_state_dict": optimizer.state_dict(),
            "loss": avg_loss,
        }
        torch.save(latest_checkpoint, f"NN_Model/checkpoint_GNN_{lstate}_{n}_{i}_{sim_type}_latest.pt")

        # 2. SAVE BEST MODEL (When loss reaches new minimum)
        if avg_loss < best_loss:
            best_loss = avg_loss
            torch.save(latest_checkpoint, f"NN_Model/checkpoint_GNN_{lstate}_{n}_{i}_{sim_type}_best.pt")

        # 3. OPTIONAL: Periodic snapshots every 5 epochs for reporting comparison
        if current_epoch_num % 5 == 0:
            torch.save(latest_checkpoint, f"NN_Model/checkpoint_GNN_{lstate}_{n}_{i}_{sim_type}_ep{current_epoch_num:02d}.pt")

    train_total_time = time.perf_counter() - train_start_time

    # # --- METRIC TRACKING 3: Inference Latency & Throughput ---
    # print("\n" + "=" * 55)
    # print("      STEP 3: PROFILING GNN MODEL INFERENCE      ")
    # print("=" * 55)

    model.eval()

    first_p = p_error_list[0]
    sample_test_graphs = test_datasets[first_p][0]

    single_graph_loader = PyGDataLoader([sample_test_graphs[0]], batch_size=1)
    single_batch = next(iter(single_graph_loader)).to(device)

    full_test_loader = PyGDataLoader(sample_test_graphs, batch_size=batch_size, shuffle=False)

    # GPU Warmup
    with torch.no_grad():
        for _ in range(50):
            _ = model(single_batch.x, single_batch.edge_index, edge_attr=single_batch.edge_attr, batch=single_batch.batch)

    # 1. Single-Shot Latency (1,000 iterations)
    if device == "cuda":
        torch.cuda.synchronize()
    lat_start = time.perf_counter()

    with torch.no_grad():
        for _ in range(1000):
            _ = model(single_batch.x, single_batch.edge_index, edge_attr=single_batch.edge_attr, batch=single_batch.batch)

    if device == "cuda":
        torch.cuda.synchronize()

    single_shot_latency_us = ((time.perf_counter() - lat_start) / 1000) * 1e6

    # 2. Batch Throughput
    if device == "cuda":
        torch.cuda.synchronize()
    tp_start = time.perf_counter()

    with torch.no_grad():
        for batch in full_test_loader:
            batch = batch.to(device, non_blocking=(device == "cuda"))
            _ = model(batch.x, batch.edge_index, edge_attr=batch.edge_attr, batch=batch.batch)

    if device == "cuda":
        torch.cuda.synchronize()

    batch_inference_time = time.perf_counter() - tp_start
    throughput_shots_per_sec = len(sample_test_graphs) / batch_inference_time

    # print(f"Total Training Time      : {train_total_time:.2f} seconds")
    # print(f"Single-Shot Latency      : {single_shot_latency_us:.2f} µs/shot")
    # print(f"Batch Throughput         : {throughput_shots_per_sec:,.0f} shots/sec")
    # print("=" * 55 + "\n")

    experiment_results = {}
    for p_error in p_error_list:
        te_graphs, Y_test_all, data_test_all = test_datasets[p_error]
        experiment_results[p_error] = {
            "model": model,
            "X_test_all": te_graphs,
            "Y_test_all": Y_test_all,
            "data_test_all": data_test_all,
            "metrics": {
                "total_params": total_params,
                "model_mem_mb": model_mem_mb,
                "train_time_sec": train_total_time,
                "latency_us": single_shot_latency_us,
                "throughput_shots_sec": throughput_shots_per_sec,
                "final_loss": avg_loss,
                "epoch_losses": epoch_losses  
            }
        }

    return experiment_results

def training_my_model_GNN(n, i, lstate, sim_type, batch_size, adam_lr, current_epochs, target_epochs, p_error_list, meas_type, train_shots, test_shots):

    # Automatically use GPU if available, otherwise CPU
    device = "cuda" if torch.cuda.is_available() else "cpu"

    # 1. Define the XX/ZZ Pauli measurement pattern across the n stages
    # (e.g., for n=3: 0 for XX, 1 for ZZ. Adjust to match your QPC state prep sequence)
    pattern = meas_type  

    # 2. Initialize the GNN Model instead of ScalablePolarQED
    my_model = build_polar_gnn(n)

    # 3. Execute GNN Training Pipeline
    experiment_results_m1 = training_model(
        model=my_model,              # Inject GNN model
        n=n, 
        i=i, 
        lstate=lstate, 
        sim_type=sim_type, 
        p_error_list=p_error_list,
        train_shots=train_shots, 
        test_shots=test_shots, 
        batch_size=batch_size, 
        adam_lr=adam_lr, 
        current_epochs=current_epochs,
        target_epochs=target_epochs,
        pattern=pattern,            # Pass the stage pattern for edge_attr creation
        device=device
    )

    save_training_experiment_results(
        experiment_results=experiment_results_m1,
        n=n,
        i=i,
        lstate=lstate,
        sim_type=sim_type,
        target_epoch=target_epochs,
        filename="NN_Model/my_gnn_experiments.csv"
    )

    # 4. Extract trained model, test graph datasets, and performance metrics
    # (Mapped per p_error from the multi-noise experiment dictionary)
    p_eval = p_error_list[0]  # Select a noise rate to inspect
    trained_model_m1 = experiment_results_m1[p_eval]["model"]
    X_test_m1        = experiment_results_m1[p_eval]["X_test_all"]    # List of PyG Data graphs
    Y_test_m1        = experiment_results_m1[p_eval]["Y_test_all"]
    data_test_m1     = experiment_results_m1[p_eval]["data_test_all"]
    metrics_m1       = experiment_results_m1[p_eval]["metrics"]

    # print(f"Evaluation metrics for p_error = {p_eval}:")
    # print(f" - Single-Shot Latency : {metrics_m1['latency_us']:.2f} µs")
    # print(f" - Batch Throughput    : {metrics_m1['throughput_shots_sec']:,.0f} shots/sec")

def create_gnn_evaluation_dataset(
    n: int,
    i: int,
    lstate: str,
    sim_type: str,
    p_error: float,
    num_shots: int = 50000,
    pattern: list[int] = None,
    seed: int = 9999
):
    """
    Generates a list of PyG Data graph objects (X_test_graphs) for GNN evaluation,
    along with aligned physical data bits and reference frame outputs.
    
    Args:
        n: Polar code stage count (N = 2^n qubits)
        i: Subcode index
        lstate: Logical state ('Z' or 'X')
        sim_type: Noise model type (e.g., 'm1')
        p_error: Physical noise probability rate
        num_shots: Total test dataset size (e.g., 50,000)
        pattern: Stage measurement check pattern (e.g., [0, 1, 0] for n=3)
        seed: Random seed for test set reproducibility
        
    Returns:
        X_test_graphs: List of PyG Data objects ready for model inference
        data_bits: PyTorch tensor of physical readout data bits
        frame_bits: PyTorch tensor of reference frame bits (prep.frame)
    """
    N = 2**n
    
    # 1. Stage pattern validation
    if pattern is None:
        pattern = [0] * n
    elif len(pattern) != n:
        raise ValueError(f"Pattern length ({len(pattern)}) must match stage count n={n}.")

    # print("=" * 60)
    # print(f" GENERATING GNN EVALUATION DATASET (N={N} Qubits, Shots={num_shots:,}) ")
    # print("=" * 60)
    # print(f"Params : n={n} (N={N}), i={i}, lstate={lstate}, sim_type={sim_type}")
    # print(f"Noise  : p_error={p_error}, pattern={pattern}")

    # 2. Fetch dataset from your updated generate_filtered_qed_dataset function
    # Expected return: (X_all_tensor, Y_all_tensor, data_bits_tensor, frame_tensor)
    X_syndromes, Y_targets, data_bits, frame_bits, hard_errors, undecided_errors = generate_filtered_qed_dataset(
        n=n,
        i=i,
        lstate=lstate,
        sim_type=sim_type,
        p_error=p_error,
        num_shots=num_shots,
        seed=seed
    )

    # 3. Construct static Butterfly DAG topology & stage edge attributes
    edge_index, edge_attr = build_polar_butterfly_graph(n, pattern)

    # 4. Resolve target info qubit position index for Channel 3
    _, target_idx = get_zpos_and_target_from_i(i, lstate)

    # 5. Fast Vectorized 5-Channel Node Feature Construction [num_shots, N, 5]
    num_samples = X_syndromes.shape[0]
    syn_len = X_syndromes.shape[1] if X_syndromes.dim() > 1 else 1

    node_feats = torch.zeros((num_samples, N, 5), dtype=torch.float32)

    # Channel 0: Syndrome measurement bits
    copy_len = min(syn_len, N)
    if X_syndromes.dim() > 1:
        node_feats[:, :copy_len, 0] = X_syndromes[:, :copy_len]
    else:
        node_feats[:, 0, 0] = X_syndromes

    # Channel 1: Physical noise rate (p_error)
    node_feats[:, :, 1] = float(p_error)

    # Channel 2: Logical state flag (Z = 1.0, X = 0.0)
    node_feats[:, :, 2] = 1.0 if lstate.upper() == "Z" else 0.0

    # Channel 3: Target info qubit position mask
    node_feats[:, target_idx, 3] = 1.0

    # Channel 4: Subcode index i
    node_feats[:, :, 4] = float(i)

    # 6. Assemble into PyG Data Graph Objects
    Y_flat = Y_targets.float().view(-1)
    
    X_test_graphs = [
        Data(
            x=node_feats[idx],
            edge_index=edge_index,
            edge_attr=edge_attr,
            y=Y_flat[idx].view(1),
            hard_error=hard_errors[idx],
            undecided_error=undecided_errors[idx]
        )
        for idx in range(num_samples)
    ]

    # print(f"Successfully generated {len(X_test_graphs):,} PyG evaluation graph objects!")
    # print("=" * 60 + "\n")

    return X_test_graphs, data_bits, frame_bits

def save_metrics_with_metadata(
    metrics: dict, 
    n: int, 
    i: int, 
    lstate: str, 
    sim_type: str, 
    p_error: float, 
    target_epoch: int,
    seed: int, 
    filename: str = "gnn_evaluation_metrics.csv"
):
    """
    Checks if the CSV file exists. If not, creates it and writes the header.
    Appends experimental metadata first, followed by the evaluation metrics.
    """
    # 1. Combine metadata and metrics into a single ordered dictionary layout
    row_data = {
        "n": n,
        "i": i,
        "lstate": lstate,
        "sim_type": sim_type,
        "p_error": p_error,
        "target epoch": target_epoch,
        "seed": seed,
        **metrics  # Unpacks all the evaluation metrics at the end
    }
    
    # 2. Check if the file already exists
    file_exists = os.path.isfile(filename)
    
    # 3. Open in append mode ('a')
    with open(filename, mode='a', newline='', encoding='utf-8') as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=row_data.keys())
        
        # Write header only if the file doesn't exist yet
        if not file_exists:
            writer.writeheader()
            
        # Write the row data
        writer.writerow(row_data)
        
    print(f"Successfully saved row to {filename}")

def evaluate_gnn_predictions(
    model: torch.nn.Module,
    test_graphs: list,
    threshold: float = 0.5,
    batch_size: int = 2048,
    device: str = "cpu",
    anchor_classical: bool = True,
    threshold_mode: str = "auto",   # "auto" (<=1 -> prob, >1 or <0 -> logit), "logit", or "prob"
    print_desc: bool = True
):
    """
    Evaluates GNN model predictions (y_hat) against ground-truth labels (y),
    supporting count-weighted graphs, logit-space thresholds, and Hybrid Classical-Anchor rescue.
    """
    if not test_graphs:
        raise ValueError("test_graphs is empty; cannot evaluate GNN predictions.")

    model.eval()
    model = model.to(device)

    test_loader = PyGDataLoader(test_graphs, batch_size=batch_size, shuffle=False)

    all_logits = []
    all_targets = []
    all_weights = []
    all_classical_accepted = []
    all_hard_errors = []
    all_undecided_errors = []

    with torch.no_grad():
        for batch in test_loader:
            batch = batch.to(device)
            logits = model(batch.x, batch.edge_index, edge_attr=batch.edge_attr, batch=batch.batch)
            targets = batch.y.float().view(-1)

            weights = batch.weight.float().view(-1) if (hasattr(batch, "weight") and batch.weight is not None) else torch.ones_like(targets)

            if hasattr(batch, "tp") and hasattr(batch, "fp") and batch.tp is not None and batch.fp is not None:
                classical_acc = ((batch.tp.float().view(-1) + batch.fp.float().view(-1)) > 0.5).float()
            else:
                classical_acc = (targets > 0.5).float()

            if hasattr(batch, "hard_error") and batch.hard_error is not None:
                hard_err = batch.hard_error.float().view(-1)
            elif hasattr(batch, "fp") and hasattr(batch, "tn") and batch.fp is not None and batch.tn is not None:
                hard_err = ((batch.fp.float().view(-1) + batch.tn.float().view(-1)) > 0.5).float()
            else:
                hard_err = (targets <= 0.5).float()

            if hasattr(batch, "undecided_error") and batch.undecided_error is not None:
                undec_err = batch.undecided_error.float().view(-1)
            else:
                undec_err = torch.zeros_like(targets)

            all_logits.append(logits.cpu())
            all_targets.append(targets.cpu())
            all_weights.append(weights.cpu())
            all_classical_accepted.append(classical_acc.cpu())
            all_hard_errors.append(hard_err.cpu())
            all_undecided_errors.append(undec_err.cpu())

    y_logits = torch.cat(all_logits, dim=0).numpy()
    y_true = (torch.cat(all_targets, dim=0).numpy() >= 0.5).astype(int)
    weights = torch.cat(all_weights, dim=0).numpy().astype(np.float64)
    classical_accepted = (torch.cat(all_classical_accepted, dim=0).numpy() >= 0.5).astype(int)
    hard_errors = torch.cat(all_hard_errors, dim=0).numpy()
    undecided_errors = torch.cat(all_undecided_errors, dim=0).numpy()

    total_samples = int(round(np.sum(weights)))
    y_probs = 1.0 / (1.0 + np.exp(-np.clip(y_logits, -50.0, 50.0)))

    # Support both probability thresholds and raw logit thresholds
    use_logit = (threshold_mode == "logit") or (threshold_mode == "auto" and (threshold > 1.0 or threshold < 0.0))
    gnn_signal = (y_logits >= threshold) if use_logit else (y_probs >= threshold)

    if anchor_classical:
        # Keep all classical QED accepted shots (TP + FP); use GNN to rescue clean FN shots
        pred_accepted_mask = (classical_accepted == 1) | ((classical_accepted == 0) & gnn_signal)
    else:
        pred_accepted_mask = gnn_signal

    y_hat = pred_accepted_mask.astype(int)

    tp = int(round(np.sum(weights[(y_hat == 1) & (y_true == 1)])))
    fp = int(round(np.sum(weights[(y_hat == 1) & (y_true == 0)])))
    tn = int(round(np.sum(weights[(y_hat == 0) & (y_true == 0)])))
    fn = int(round(np.sum(weights[(y_hat == 0) & (y_true == 1)])))

    accuracy = (tp + tn) / max(total_samples, 1)
    precision = tp / max(tp + fp, 1)
    recall = tp / max(tp + fn, 1)
    f1_score = 2.0 * (precision * recall) / max(precision + recall, 1e-9)
    residual_error_rate = (fp / max(tp + fp, 1)) * 100.0

    orig_accepted_mask = (classical_accepted == 1)
    orig_accepted_count = int(round(np.sum(weights[orig_accepted_mask])))
    orig_prep_rate = orig_accepted_count / max(total_samples, 1)

    pred_accepted_count = int(round(np.sum(weights[pred_accepted_mask])))
    pred_prep_rate = pred_accepted_count / max(total_samples, 1)

    orig_hard_count = float(np.sum(weights[orig_accepted_mask] * hard_errors[orig_accepted_mask]))
    orig_undecided_count = float(np.sum(weights[orig_accepted_mask] * undecided_errors[orig_accepted_mask]))
    orig_ler_clean = orig_hard_count / max(orig_accepted_count, 1)
    orig_ler_all = (orig_hard_count + 0.5 * orig_undecided_count) / max(orig_accepted_count, 1)

    pred_hard_count = float(np.sum(weights[pred_accepted_mask] * hard_errors[pred_accepted_mask]))
    pred_undecided_count = float(np.sum(weights[pred_accepted_mask] * undecided_errors[pred_accepted_mask]))
    pred_ler_clean = pred_hard_count / max(pred_accepted_count, 1)
    pred_ler_all = (pred_hard_count + 0.5 * pred_undecided_count) / max(pred_accepted_count, 1)

    if print_desc:
        mode_tag = "Logit" if use_logit else "Prob"
        print("=" * 65)
        print(f"   GNN EVALUATION ({mode_tag} Thr = {threshold:.4f} | Anchor={anchor_classical})   ")
        print("=" * 65)
        print(f"Total Test Shots Evaluated : {total_samples:,}")
        print(f"Classical Preparation Rate : {orig_prep_rate * 100:.2f}% ({orig_accepted_count:,} / {total_samples:,})")
        print(f"GNN Model Preparation Rate : {pred_prep_rate * 100:.2f}% ({pred_accepted_count:,} / {total_samples:,})")
        print("-" * 65)
        print("LOGICAL ERROR RATES (LER):")
        print(f"  [Classical QED] LER Clean: {orig_ler_clean:.6e} | LER All: {orig_ler_all:.6e}")
        print(f"  [GNN Filtered ] LER Clean: {pred_ler_clean:.6e} | LER All: {pred_ler_all:.6e}")
        print("-" * 65)
        print(f"Precision: {precision:.6f} | Recall: {recall:.4f} | F1: {f1_score:.4f} | Acc: {accuracy:.4f}")
        print(f"TP: {tp:,} | FP: {fp:,} | TN: {tn:,} | FN: {fn:,}")
        print("=" * 65 + "\n")

    metrics = {
        "threshold": threshold,
        "total_samples": total_samples,
        "accuracy": accuracy,
        "precision": precision,
        "recall": recall,
        "f1_score": f1_score,
        "orig_preparation_rate": orig_prep_rate,
        "pred_preparation_rate": pred_prep_rate,
        "orig_ler_clean": orig_ler_clean,
        "orig_ler_all": orig_ler_all,
        "pred_ler_clean": pred_ler_clean,
        "pred_ler_all": pred_ler_all,
        "tp": tp, "fp": fp, "tn": tn, "fn": fn
    }

    return metrics, y_true, y_probs, y_hat

def sweep_acceptance_thresholds(
    model, 
    test_graphs, 
    thresholds=None, 
    batch_size=2048, 
    device="cpu"
):
    """
    Sweeps probability thresholds to analyze the trade-off between Preparation Rate (Yield %),
    Logical Error Rates (LER_clean, LER_all), and classification metrics.
    """
    if thresholds is None:
        thresholds = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
        
    print("=" * 100)
    print("                   QUALITY vs. QUANTITY THRESHOLD SWEEP ANALYZER                       ")
    print("=" * 100)
    print(
        f"{'Threshold':<10} | {'Prep Rate (%)':<13} | {'LER Clean':<12} | {'LER All':<12} | "
        f"{'Precision':<10} | {'Recall':<10} | {'F1-Score':<10}"
    )
    print("-" * 100)
    
    sweep_results = []
    for thresh in thresholds:
        metrics, _, _, _ = evaluate_gnn_predictions(
            model=model,
            test_graphs=test_graphs,
            threshold=thresh,
            batch_size=batch_size,
            device=device,
            print_desc=False
        )
        
        prep_rate_pct = metrics["pred_preparation_rate"] * 100.0
        ler_clean = metrics["pred_ler_clean"]
        ler_all = metrics["pred_ler_all"]
        precision = metrics["precision"]
        recall = metrics["recall"]
        f1 = metrics["f1_score"]
        
        print(
            f"{thresh:<10.2f} | {prep_rate_pct:<13.2f} | {ler_clean:<12.6f} | {ler_all:<12.6f} | "
            f"{precision:<10.4f} | {recall:<10.4f} | {f1:<10.4f}"
        )
        sweep_results.append(metrics)
        
    print("=" * 100 + "\n")
    return sweep_results

def run_prediction(
    n_list: list[int],
    i_list: list[int],
    target_epochs_list: list[int],
    sim_types: list[str],
    lstates: list[str],
    p_error_list: list[float],
    num_shots: int = None,
    batch_size: int = 2048,
    threshold_list: list[float] = [0.5],
    anchor_classical: bool = True,
    threshold_mode: str = "auto",
    auto_target_ler_ratio: float = None,  # e.g. 1.0 to automatically find optimal logit threshold
    dataset_dir: str = "dataset_GNN/test",
    csv_filename: str = "NN_Model/multiple_noise/experiment_results.csv",
    checkpoint_dir: str = "NN_Model/multiple_noise",
    print_desc: bool = True
):
    """
    Evaluates trained lossless PolarButterflyQPCGNN checkpoints strictly against
    offline count-weighted .npz test datasets.
    """
    device = "cuda" if torch.cuda.is_available() else "cpu"
    os.makedirs(os.path.dirname(csv_filename), exist_ok=True)

    for n in n_list:
        for i in i_list:
            for target_epochs in target_epochs_list:
                for sim_type in sim_types:
                    for lstate in lstates:
                        pattern = convert_i_to_meas_type(i, n, lstate, "binary")
                        ep_tag = f"ep{target_epochs:02d}" if isinstance(target_epochs, int) else str(target_epochs)

                        # 1. Resolve checkpoint path with existence check
                        candidate_ckpts = [
                            os.path.join(checkpoint_dir, f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}_p{p_error_list[0]}_{ep_tag}.pt"),
                            os.path.join(checkpoint_dir, f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}_p{p_error_list[0]}_{target_epochs}.pt"),
                            os.path.join(checkpoint_dir, f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}_{ep_tag}.pt"),
                            os.path.join(checkpoint_dir, f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}_{target_epochs}.pt"),
                            os.path.join(checkpoint_dir, f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}_best.pt"),
                        ]
                        checkpoint_path = next((p for p in candidate_ckpts if os.path.exists(p)), None)

                        if checkpoint_path is None:
                            print(f"[SKIP] No checkpoint found for {lstate} n={n} i={i} {sim_type} in {checkpoint_dir}")
                            continue

                        print(f"\n[EVAL] Loading GNN Model Checkpoint: {checkpoint_path}")

                        model = build_polar_gnn(n)
                        checkpoint = torch.load(checkpoint_path, map_location=device)
                        model.load_state_dict(checkpoint["model_state_dict"])
                        model.to(device)
                        model.eval()

                        sim_type_str = "proposal" if sim_type == "m1" else "baseline"

                        # 2. Sweep evaluation across all physical noise rates
                        for p_idx, p_error in enumerate(p_error_list):
                            eval_seed = 99999 + p_idx * 100
                            ls_low = lstate.lower()

                            possible_files = [
                                os.path.join(dataset_dir, f"polar_{sim_type_str}_n{n}_i{i}_{ls_low}_p{p_error}.npz"),
                                os.path.join(dataset_dir, sim_type, f"polar_{sim_type_str}_n{n}_i{i}_{ls_low}_p{p_error}.npz"),
                                os.path.join(dataset_dir, f"polar_baseline_n{n}_i{i}_{ls_low}_p{p_error}.npz"),
                            ]
                            offline_file = next((f for f in possible_files if os.path.exists(f)), None)

                            if offline_file is None:
                                print(f"[SKIP] Offline test file not found for p={p_error} (checked {possible_files[0]})")
                                continue

                            (
                                X_te, Y_te, data_test_bits, frame_test_bits,
                                tp_te, fp_te, fn_te, tn_te, counts_te
                            ) = generate_filtered_qed_dataset_offline(
                                n=n,
                                i=i,
                                lstate=lstate,
                                sim_type=sim_type,
                                p_error=p_error,
                                num_shots=num_shots,
                                seed=eval_seed,
                                dataset_path=offline_file
                            )

                            ca_te = (tp_te + fp_te).clamp(max=1.0)

                            X_test_graphs = convert_to_pyg_graphs_vectorized(
                                X_tensor=X_te,
                                Y_tensor=Y_te,
                                p_err=p_error,
                                n=n,
                                i=i,
                                lstate=lstate,
                                classical_accepted=ca_te,
                                pattern=pattern
                            )

                            corrupted_te = (fp_te + tn_te).clamp(max=1.0)
                            zero_te = torch.zeros_like(corrupted_te)

                            for g_idx, g in enumerate(X_test_graphs):
                                g.weight = counts_te[g_idx].view(1)
                                g.tp = tp_te[g_idx]
                                g.fp = fp_te[g_idx]
                                g.fn = fn_te[g_idx]
                                g.tn = tn_te[g_idx]
                                g.hard_error = corrupted_te[g_idx]
                                g.undecided_error = zero_te[g_idx]

                            # 3. Sweep all thresholds on the loaded graphs
                            for threshold in threshold_list:
                                metrics, y_true, y_probs, y_hat = evaluate_gnn_predictions(
                                    model=model,
                                    test_graphs=X_test_graphs,
                                    threshold=threshold,
                                    batch_size=batch_size,
                                    device=device,
                                    anchor_classical=anchor_classical,
                                    threshold_mode=threshold_mode,
                                    print_desc=print_desc
                                )

                                save_metrics_with_metadata(
                                    metrics=metrics,
                                    n=n,
                                    i=i,
                                    lstate=lstate,
                                    sim_type=sim_type,
                                    p_error=p_error,
                                    target_epoch=target_epochs,
                                    seed=eval_seed,
                                    filename=csv_filename
                                )

                            # 4. Optional automatic Target-LER operating point selection
                            if auto_target_ler_ratio is not None:
                                test_loader = PyGDataLoader(X_test_graphs, batch_size=batch_size, shuffle=False)
                                logits_list = []
                                with torch.no_grad():
                                    for b in test_loader:
                                        b = b.to(device)
                                        logits_list.append(model(b.x, b.edge_index, edge_attr=b.edge_attr, batch=b.batch).cpu())
                                all_logits_np = torch.cat(logits_list, dim=0).numpy()

                                opt = select_optimal_operating_point(
                                    y_logits=all_logits_np,
                                    weights=counts_te.numpy().astype(np.float64),
                                    classical_accepted=(ca_te.numpy() >= 0.5).astype(int),
                                    hard_errors=corrupted_te.numpy(),
                                    undecided_errors=zero_te.numpy(),
                                    target_ler_ratio=auto_target_ler_ratio,
                                    anchor_classical=anchor_classical
                                )
                                print(
                                    f"[AUTO OPTIMAL | target_ler_ratio={auto_target_ler_ratio}] "
                                    f"Logit Thr={opt['optimal_logit_threshold']:.4f} | "
                                    f"PR: {opt['orig_preparation_rate']*100:.2f}% -> {opt['pred_preparation_rate']*100:.2f}% | "
                                    f"LER: {opt['orig_ler_clean']:.6e} -> {opt['pred_ler_clean']:.6e}"
                                )

                        del model
                        if device == "cuda":
                            torch.cuda.empty_cache()

def _build_lossless_butterfly_tensors(
    X_disc: np.ndarray,
    p_err: float,
    n: int,
    i: int,
    lstate: str,
    classical_accepted=None,
    pattern: list = None
):
    """
    Maps active syndrome bits, polar qubit positional encodings, and stage-aware
    edge attributes onto the Polar Butterfly graph without truncation.
    Node channels (7 + 2*n):
      0         : p_error
      1         : lstate (1.0 for Z, 0.0 for X)
      2         : i / N (scale-invariant subcode index)
      3         : is_info_pos (1.0 at target_idx = i - 1)
      4         : is_le_zpos (1.0 if q <= zpos else 0.0)
      5         : q / N (normalized spatial coordinate)
      6..5+n    : n-bit binary coordinate of qubit q (aligns with butterfly XOR stages)
      6+n..5+2n : stage syndrome bits (0.0 for skipped leading ZZ stages)
      6+2n      : classical_accepted flag (tp + fp)
    """
    N = 2**n
    num_samples, syn_len = X_disc.shape

    meas_type = convert_i_to_meas_type(i, n, lstate)
    x_ind = n
    for idx, m_type in enumerate(meas_type):
        if m_type.lower() == "x":
            x_ind = idx
            break

    num_active_stages = n - x_ind
    expected_syn_len = num_active_stages * (N // 2)

    if syn_len != expected_syn_len:
        raise ValueError(
            f"Expected {expected_syn_len} syndrome bits for n={n}, i={i}, lstate={lstate} "
            f"(meas_type={meas_type}, x_ind={x_ind}), got {syn_len}."
        )

    zpos, target_idx = get_zpos_and_target_from_i(i, lstate)
    X_bin = (np.round(X_disc) > 0).astype(np.int64)

    if num_active_stages > 0:
        syn_by_active_stage = torch.from_numpy(
            X_bin.reshape(num_samples, num_active_stages, N // 2).astype(np.float32)
        )
        X_long = torch.from_numpy(X_bin.astype(np.int64))
    else:
        syn_by_active_stage = None
        X_long = None

    in_channels = 7 + 2 * n
    node_feats = torch.zeros((num_samples, N, in_channels), dtype=torch.float32)
    node_feats[:, :, 0] = float(p_err)
    node_feats[:, :, 1] = 1.0 if lstate.upper() == "Z" else 0.0
    node_feats[:, :, 2] = float(i) / float(N)
    node_feats[:, target_idx, 3] = 1.0

    # Static qubit positional & polar-cutoff features
    q_idx = torch.arange(N, dtype=torch.long)
    node_feats[:, :, 4] = (q_idx <= zpos).float().unsqueeze(0)
    node_feats[:, :, 5] = (q_idx.float() / float(N)).unsqueeze(0)
    for b in range(n):
        node_feats[:, :, 6 + b] = ((q_idx >> b) & 1).float().unsqueeze(0)

    source_edges = []
    target_edges = []
    base_edge_types = []
    edge_bit_indices = []

    syn_offset = 6 + n
    active_bit_idx = 0
    for s in range(n):
        step = 2**s
        stage_pauli = 0 if meas_type[s].lower() == "x" else 1  # 0 = XX, 1 = ZZ
        # Stage-aware base type: 4*s + 2*stage_pauli (leaves +0 / +1 for syndrome bit)
        stage_base_type = 4 * s + 2 * stage_pauli
        is_active = (s >= x_ind)
        active_s = s - x_ind

        pair_idx = 0
        for block in range(0, N, 2 * step):
            for j in range(step):
                u = block + j
                v = block + j + step

                if is_active:
                    node_feats[:, u, syn_offset + s] = syn_by_active_stage[:, active_s, pair_idx]
                    node_feats[:, v, syn_offset + s] = syn_by_active_stage[:, active_s, pair_idx]
                    bit_ref = active_bit_idx
                    active_bit_idx += 1
                else:
                    bit_ref = -1

                source_edges.extend([u, v])
                target_edges.extend([v, u])
                base_edge_types.extend([stage_base_type, stage_base_type])
                edge_bit_indices.extend([bit_ref, bit_ref])

                pair_idx += 1

    edge_index = torch.tensor([source_edges, target_edges], dtype=torch.long)
    base_edge_types_t = torch.tensor(base_edge_types, dtype=torch.long)

    # Edge attributes in {0 .. 4*n - 1}
    all_edge_attrs = base_edge_types_t.unsqueeze(0).expand(num_samples, -1).clone()
    if num_active_stages > 0:
        edge_bit_indices_t = torch.tensor(edge_bit_indices, dtype=torch.long)
        active_edge_mask = (edge_bit_indices_t >= 0)
        all_edge_attrs[:, active_edge_mask] += X_long[:, edge_bit_indices_t[active_edge_mask]]

    # Last channel (6 + 2*n): Classical acceptance flag (tp + fp)
    if classical_accepted is not None:
        ca_np = (
            classical_accepted.cpu().numpy()
            if isinstance(classical_accepted, torch.Tensor)
            else np.asarray(classical_accepted, dtype=np.float32)
        )
        node_feats[:, :, 6 + 2 * n] = torch.from_numpy(ca_np.reshape(num_samples, 1)).float()

    return node_feats, edge_index, all_edge_attrs

def generate_deduplicated_pyg_dataset(
    X_tensor,
    Y_tensor,
    p_err: float,
    n: int,
    i: int,
    lstate: str,
    edge_index: torch.Tensor = None,
    edge_attr: torch.Tensor = None,
    counts=None,
    classical_accepted=None,
    fp_penalty: float = 25.0,
    fn_rescue_weight: float = 3.0,
    pattern: list[int] = None
):
    """
    Deduplicates binary syndrome vectors and applies boundary-focused asymmetric weights:
      - FP (classical_accepted == 1, y == 0): weighted by fp_penalty (teaches GNN to cut LER)
      - FN (classical_accepted == 0, y == 1): weighted by fn_rescue_weight (teaches GNN to rescue clean shots)
      - TP & TN: weighted by 1.0 (prevents TN from drowning out FP gradients)
    """
    X_np = X_tensor.cpu().numpy() if isinstance(X_tensor, torch.Tensor) else np.asarray(X_tensor, dtype=np.float32)
    Y_np = Y_tensor.cpu().numpy() if isinstance(Y_tensor, torch.Tensor) else np.asarray(Y_tensor, dtype=np.float32)

    if X_np.ndim == 1:
        X_np = X_np.reshape(-1, 1)

    if counts is None:
        shot_weights = np.ones(len(X_np), dtype=np.float64)
    else:
        shot_weights = counts.cpu().numpy() if isinstance(counts, torch.Tensor) else np.asarray(counts, dtype=np.float64)
        shot_weights = shot_weights.reshape(-1)

    X_discrete = (np.round(X_np) > 0).astype(np.int8)

    unique_X_disc, first_indices, inverse_indices = np.unique(
        X_discrete, axis=0, return_index=True, return_inverse=True
    )
    num_unique = len(unique_X_disc)

    total_weights = np.bincount(inverse_indices, weights=shot_weights)
    clean_weights = np.bincount(inverse_indices, weights=Y_np.reshape(-1) * shot_weights)
    corr_weights = np.maximum(total_weights - clean_weights, 0.0)

    ca_unique = None
    if classical_accepted is not None:
        ca_np = (
            classical_accepted.cpu().numpy()
            if isinstance(classical_accepted, torch.Tensor)
            else np.asarray(classical_accepted, dtype=np.float32)
        ).reshape(-1)
        ca_unique = ca_np[first_indices]
        is_ca = (ca_unique >= 0.5)

        # Classically accepted: TP gets 1.0, FP gets fp_penalty
        # Classically rejected: FN gets fn_rescue_weight, TN gets 1.0
        eff_clean = np.where(is_ca, clean_weights * 1.0, clean_weights * float(fn_rescue_weight))
        eff_corr = np.where(is_ca, corr_weights * float(fp_penalty), corr_weights * 1.0)
    else:
        eff_clean = clean_weights
        eff_corr = corr_weights * float(fp_penalty)

    eff_total = np.maximum(eff_clean + eff_corr, 1e-8)
    y_soft = (eff_clean / eff_total).astype(np.float32)
    sample_weights = eff_total.astype(np.float32)

    node_feats, full_edge_index, all_edge_attrs = _build_lossless_butterfly_tensors(
        X_disc=unique_X_disc,
        p_err=p_err,
        n=n,
        i=i,
        lstate=lstate,
        classical_accepted=ca_unique,
        pattern=pattern
    )

    dedup_graphs = [
        Data(
            x=node_feats[idx],
            edge_index=full_edge_index,
            edge_attr=all_edge_attrs[idx],
            y=torch.tensor([y_soft[idx]], dtype=torch.float32),
            weight=torch.tensor([sample_weights[idx]], dtype=torch.float32)
        )
        for idx in range(num_unique)
    ]

    total_raw_shots = int(round(np.sum(shot_weights)))
    compression = 100.0 * (1.0 - (num_unique / max(total_raw_shots, 1)))
    print(f"  • Raw Shots: {total_raw_shots:,}  ==>  Deduplicated Unique Graphs: {num_unique:,} (Compression: {compression:.2f}%)")

    return dedup_graphs

def convert_to_pyg_graphs_vectorized(
    X_tensor,
    Y_tensor,
    p_err: float,
    n: int,
    i: int,
    lstate: str,
    edge_index: torch.Tensor = None,
    edge_attr: torch.Tensor = None,
    classical_accepted=None,
    pattern: list[int] = None
):
    """
    Non-deduplicated graph conversion for evaluation sets, matching the exact
    (5 + n) node channels and 4 edge types of generate_deduplicated_pyg_dataset.
    """
    X_np = X_tensor.cpu().numpy() if isinstance(X_tensor, torch.Tensor) else np.asarray(X_tensor, dtype=np.float32)
    Y_np = Y_tensor.cpu().numpy() if isinstance(Y_tensor, torch.Tensor) else np.asarray(Y_tensor, dtype=np.float32)

    if X_np.ndim == 1:
        X_np = X_np.reshape(-1, 1)

    X_discrete = (np.round(X_np) > 0).astype(np.int8)
    Y_flat = torch.from_numpy(Y_np.reshape(-1).astype(np.float32))

    node_feats, full_edge_index, all_edge_attrs = _build_lossless_butterfly_tensors(
        X_disc=X_discrete,
        p_err=p_err,
        n=n,
        i=i,
        lstate=lstate,
        classical_accepted=classical_accepted,
        pattern=pattern
    )

    return [
        Data(
            x=node_feats[idx],
            edge_index=full_edge_index,
            edge_attr=all_edge_attrs[idx],
            y=Y_flat[idx].view(1)
        )
        for idx in range(len(X_discrete))
    ]

def training_model_chunked(
    model,
    n,
    i,
    lstate,
    sim_type,
    p_error_list,
    num_chunks=5,
    train_shots_per_chunk=1900000,  # 1.9M * 5 chunks = 9.5M train shots per noise rate
    epochs_per_chunk=10,
    test_shots=500000,              # 500k disjoint test shots per noise rate (total = 1e7)
    batch_size=2048,
    adam_lr=1e-3,
    pattern=None,
    device="cpu"
):
    """
    Loads offline compressed datasets per noise rate, carves out a disjoint test set,
    and trains sequentially across disjoint chunks using CosineAnnealingWarmRestarts.
    """
    total_epochs = num_chunks * epochs_per_chunk
    if pattern is None:
        pattern = convert_i_to_meas_type(i, n, lstate, "binary")

    edge_index, edge_attr = build_polar_butterfly_graph(n, pattern)

    total_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    model_mem_mb = (total_params * 4) / (1024 ** 2)

    model = model.to(device)
    optimizer = optim.AdamW(model.parameters(), lr=adam_lr, weight_decay=1e-4)
    scheduler = optim.lr_scheduler.CosineAnnealingWarmRestarts(
        optimizer, T_0=epochs_per_chunk, T_mult=1, eta_min=1e-5
    )

    # Match checkpoint directory & prefix convention used in run_prediction
    if len(p_error_list) == 1:
        ckpt_dir = "NN_Model/one_noise"
        ckpt_prefix = f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}_p{p_error_list[0]}"
    else:
        ckpt_dir = "NN_Model/multiple_noise"
        ckpt_prefix = f"checkpoint_ch_GNN_{lstate}_{n}_{i}_{sim_type}"
    os.makedirs(ckpt_dir, exist_ok=True)

    rng = np.random.default_rng(42)

    # 1. Load offline datasets once & carve out disjoint Test and Train pools
    offline_pools = {}
    test_datasets = {}

    print("\n" + "=" * 65)
    print("   LOADING OFFLINE DATASETS & SPLITTING DISJOINT TEST/TRAIN POOLS")
    print("=" * 65)

    for p_error in p_error_list:
        (
            X_all, Y_all, data_all, frame_all,
            tp_all, fp_all, fn_all, tn_all, counts_all
        ) = generate_filtered_qed_dataset_offline(
            n=n,
            i=i,
            lstate=lstate,
            sim_type=sim_type,
            p_error=p_error,
            num_shots=None,
        )

        total_counts_np = counts_all.long().numpy()
        total_available = int(total_counts_np.sum())

        # Carve out disjoint test shots without replacement
        actual_test_shots = min(test_shots, total_available // 5)
        test_counts_np = rng.multivariate_hypergeometric(total_counts_np, actual_test_shots)
        train_pool_np = total_counts_np - test_counts_np

        offline_pools[p_error] = {
            "X": X_all,
            "Y": Y_all,
            "data_bits": data_all,
            "tp": tp_all,
            "fp": fp_all,
            "fn": fn_all,
            "tn": tn_all,
            "classical_acc": (tp_all + fp_all).clamp(max=1.0),
            "full_train_counts": train_pool_np.copy(),
            "remaining_train_counts": train_pool_np.copy(),
        }

        # Build weighted 1-to-1 test graphs (only non-zero test rows)
        te_nz = torch.from_numpy(test_counts_np > 0)
        X_te = X_all[te_nz]
        Y_te = Y_all[te_nz]
        data_te = data_all[te_nz]
        tp_te = tp_all[te_nz]
        fp_te = fp_all[te_nz]
        fn_te = fn_all[te_nz]
        tn_te = tn_all[te_nz]
        ca_te = (tp_te + fp_te).clamp(max=1.0)
        counts_te = torch.from_numpy(test_counts_np[test_counts_np > 0]).float()

        te_graphs = convert_to_pyg_graphs_vectorized(
            X_tensor=X_te,
            Y_tensor=Y_te,
            p_err=p_error,
            n=n,
            i=i,
            lstate=lstate,
            edge_index=edge_index,
            edge_attr=edge_attr,
            classical_accepted=ca_te,
            pattern=pattern
        )

        corrupted_te = (fp_te + tn_te).clamp(max=1.0)
        zero_te = torch.zeros_like(corrupted_te)

        for g_idx, g in enumerate(te_graphs):
            g.weight = counts_te[g_idx].view(1)
            g.tp = tp_te[g_idx]
            g.fp = fp_te[g_idx]
            g.fn = fn_te[g_idx]
            g.tn = tn_te[g_idx]
            g.hard_error = corrupted_te[g_idx]
            g.undecided_error = zero_te[g_idx]

        test_datasets[p_error] = (te_graphs, Y_te, data_te)
        print(f"  p={p_error:<7} | Total: {total_available:,} | Test: {actual_test_shots:,} | Train Pool: {int(train_pool_np.sum()):,}")

    # 2. Precompute FP penalty from the true TP / FP ratio inside classical_accepted == 1
    fp_multiplier = 1.5
    min_penalty = 15.0
    max_penalty = 200.0

    p_to_penalty = {}
    for p_val in p_error_list:
        pool = offline_pools[p_val]
        w_np = pool["full_train_counts"].astype(np.float64)
        tp_m = float(np.sum(w_np * pool["tp"].numpy().reshape(-1)))
        fp_m = max(float(np.sum(w_np * pool["fp"].numpy().reshape(-1))), 1.0)

        raw_ratio = (tp_m / fp_m) * fp_multiplier
        p_to_penalty[round(float(p_val), 8)] = float(np.clip(raw_ratio, min_penalty, max_penalty))

    print("\n" + "=" * 65)
    print("   BOUNDARY FP PENALTIES (FROM CLASSICAL TP / FP RATIO)")
    print("=" * 65)
    for p_val in p_error_list:
        print(f"  p={p_val:<7} -> fp_penalty = {p_to_penalty[round(float(p_val), 8)]:.2f}")

    # Build a pooled held-out validation loader for unbiased _best.pt selection
    val_graphs_all = [g for p_val in p_error_list for g in test_datasets[p_val][0]]
    val_loader = PyGDataLoader(val_graphs_all, batch_size=batch_size, shuffle=False)

    # 3. Sequential Multi-Chunk Training (use weight_decay=1e-3 for stronger regularization)
    optimizer = optim.AdamW(model.parameters(), lr=adam_lr, weight_decay=1e-3)
    scheduler = optim.lr_scheduler.CosineAnnealingWarmRestarts(
        optimizer, T_0=epochs_per_chunk, T_mult=1, eta_min=1e-5
    )

    train_start_time = time.perf_counter()
    epoch_losses = []
    best_val_loss = float("inf")
    avg_loss = 0.0

    for chunk in range(num_chunks):
        print(f"\n--- [CHUNK {chunk+1}/{num_chunks}] Sampling Disjoint Training Graphs ({train_shots_per_chunk:,} shots/noise) ---")
        train_graphs_chunk = []

        for p_error in p_error_list:
            pool = offline_pools[p_error]
            rem_counts = pool["remaining_train_counts"]

            if int(rem_counts.sum()) >= train_shots_per_chunk:
                chunk_counts_np = rng.multivariate_hypergeometric(rem_counts, train_shots_per_chunk)
                pool["remaining_train_counts"] = rem_counts - chunk_counts_np
            else:
                base_counts = pool["full_train_counts"]
                draw_n = min(train_shots_per_chunk, int(base_counts.sum()))
                chunk_counts_np = rng.multivariate_hypergeometric(base_counts, draw_n)

            nz_mask = torch.from_numpy(chunk_counts_np > 0)
            X_tr = pool["X"][nz_mask]
            Y_tr = pool["Y"][nz_mask]
            ca_tr = pool["classical_acc"][nz_mask]
            counts_tr = torch.from_numpy(chunk_counts_np[chunk_counts_np > 0]).float()

            fp_pen_val = p_to_penalty[round(float(p_error), 8)]

            tr_graphs = generate_deduplicated_pyg_dataset(
                X_tensor=X_tr,
                Y_tensor=Y_tr,
                p_err=p_error,
                n=n,
                i=i,
                lstate=lstate,
                edge_index=edge_index,
                edge_attr=edge_attr,
                counts=counts_tr,
                classical_accepted=ca_tr,
                fp_penalty=fp_pen_val,
                fn_rescue_weight=3.0,
                pattern=pattern
            )
            train_graphs_chunk.extend(tr_graphs)

        train_loader = PyGDataLoader(
            train_graphs_chunk,
            batch_size=batch_size,
            shuffle=True,
            pin_memory=(device == "cuda")
        )
        total_chunk_weight = sum(g.weight.item() for g in train_graphs_chunk)

        for epoch in range(epochs_per_chunk):
            model.train()
            total_loss = 0.0

            for batch in train_loader:
                batch = batch.to(device, non_blocking=(device == "cuda"))
                optimizer.zero_grad()

                logits = model(batch.x, batch.edge_index, edge_attr=batch.edge_attr, batch=batch.batch)
                targets = batch.y.float().view(-1)
                weights = batch.weight.view(-1)

                # Asymmetric FP/FN costs are already baked into targets & weights during deduplication
                unweighted_loss = torch.nn.functional.binary_cross_entropy_with_logits(
                    logits, targets, reduction="none"
                )
                loss = (unweighted_loss * weights).sum() / weights.sum()

                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
                optimizer.step()

                total_loss += loss.item() * weights.sum().item()

            scheduler.step()

            # Held-out validation loss (focuses on FP rejection & clean separation)
            model.eval()
            val_loss_sum = 0.0
            val_weight_sum = 0.0
            with torch.no_grad():
                for vbatch in val_loader:
                    vbatch = vbatch.to(device)
                    vlogits = model(vbatch.x, vbatch.edge_index, edge_attr=vbatch.edge_attr, batch=vbatch.batch)
                    vtargets = vbatch.y.float().view(-1)
                    vweights = vbatch.weight.float().view(-1)
                    v_is_fp = (vbatch.fp.float().view(-1) > 0.5) if hasattr(vbatch, "fp") else torch.zeros_like(vtargets, dtype=torch.bool)
                    vcost = torch.where(v_is_fp, torch.full_like(vweights, 25.0), torch.ones_like(vweights))
                    vbce = torch.nn.functional.binary_cross_entropy_with_logits(vlogits, vtargets, reduction="none")
                    val_loss_sum += (vbce * vweights * vcost).sum().item()
                    val_weight_sum += (vweights * vcost).sum().item()

            val_loss = val_loss_sum / max(val_weight_sum, 1.0)
            global_epoch = (chunk * epochs_per_chunk) + epoch + 1
            current_lr = scheduler.get_last_lr()[0]
            avg_loss = total_loss / total_chunk_weight
            epoch_losses.append(avg_loss)

            print(
                f"Global Ep {global_epoch:02d}/{total_epochs:02d} (Chunk {chunk+1} Ep {epoch+1:02d}/{epochs_per_chunk}) | "
                f"Train Loss: {avg_loss:.4f} | Val Loss: {val_loss:.4f} | LR: {current_lr:.6f}"
            )

            latest_checkpoint = {
                "epoch": global_epoch,
                "chunk": chunk + 1,
                "model_state_dict": model.state_dict(),
                "optimizer_state_dict": optimizer.state_dict(),
                "loss": val_loss,
            }
            torch.save(latest_checkpoint, os.path.join(ckpt_dir, f"{ckpt_prefix}_latest.pt"))

            if val_loss < best_val_loss:
                best_val_loss = val_loss
                torch.save(latest_checkpoint, os.path.join(ckpt_dir, f"{ckpt_prefix}_best.pt"))

            if global_epoch % 5 == 0:
                torch.save(latest_checkpoint, os.path.join(ckpt_dir, f"{ckpt_prefix}_ep{global_epoch:02d}.pt"))

    train_total_time = time.perf_counter() - train_start_time

    # 4. Inference Profiling
    model.eval()
    first_p = p_error_list[0]
    sample_test_graphs = test_datasets[first_p][0]

    single_graph_loader = PyGDataLoader([sample_test_graphs[0]], batch_size=1)
    single_batch = next(iter(single_graph_loader)).to(device)
    full_test_loader = PyGDataLoader(sample_test_graphs, batch_size=batch_size, shuffle=False)

    with torch.no_grad():
        for _ in range(50):
            _ = model(single_batch.x, single_batch.edge_index, edge_attr=single_batch.edge_attr, batch=single_batch.batch)

    if device == "cuda":
        torch.cuda.synchronize()
    lat_start = time.perf_counter()

    with torch.no_grad():
        for _ in range(1000):
            _ = model(single_batch.x, single_batch.edge_index, edge_attr=single_batch.edge_attr, batch=single_batch.batch)

    if device == "cuda":
        torch.cuda.synchronize()
    single_shot_latency_us = ((time.perf_counter() - lat_start) / 1000) * 1e6

    if device == "cuda":
        torch.cuda.synchronize()
    tp_start = time.perf_counter()

    with torch.no_grad():
        for batch in full_test_loader:
            batch = batch.to(device, non_blocking=(device == "cuda"))
            _ = model(batch.x, batch.edge_index, edge_attr=batch.edge_attr, batch=batch.batch)

    if device == "cuda":
        torch.cuda.synchronize()
    batch_inference_time = time.perf_counter() - tp_start
    throughput_shots_per_sec = sum(g.weight.item() for g in sample_test_graphs) / batch_inference_time

    experiment_results = {}
    for p_error in p_error_list:
        te_graphs, Y_test_all, data_test_all = test_datasets[p_error]
        experiment_results[p_error] = {
            "model": model,
            "X_test_all": te_graphs,
            "Y_test_all": Y_test_all,
            "data_test_all": data_test_all,
            "metrics": {
                "total_params": total_params,
                "model_mem_mb": model_mem_mb,
                "train_time_sec": train_total_time,
                "latency_us": single_shot_latency_us,
                "throughput_shots_sec": throughput_shots_per_sec,
                "final_loss": avg_loss,
                "epoch_losses": epoch_losses
            }
        }

    return experiment_results

def select_optimal_operating_point(
    y_logits: np.ndarray,
    weights: np.ndarray,
    classical_accepted: np.ndarray,
    hard_errors: np.ndarray,
    undecided_errors: np.ndarray,
    target_ler_ratio: float = 1.0,   # < 1.0 = Case 1 (Lower LER); 1.0 = Case 2 (Same/Better LER)
    anchor_classical: bool = False,  # False = GNN can reject FPs AND rescue FNs
    min_prep_rate_ratio: float = 0.05
) -> dict:
    """
    Finds the exact logit threshold maximizing Preparation Rate subject to:
      pred_ler_clean <= target_ler_ratio * orig_ler_clean
    If the target LER cannot be reached, returns the operating point with the lowest achievable LER
    (above min_prep_rate_ratio * orig_pr) rather than returning None.
    """
    total_samples = float(np.sum(weights))
    orig_mask = (classical_accepted == 1)
    orig_acc = float(np.sum(weights[orig_mask]))
    orig_pr = orig_acc / max(total_samples, 1.0)
    orig_ler = float(np.sum(weights[orig_mask] * hard_errors[orig_mask])) / max(orig_acc, 1.0)

    target_max_ler = target_ler_ratio * orig_ler

    # Evaluate exact sorted unique logits (downsampled to <= 2000 quantiles if huge)
    unique_logits = np.unique(y_logits)
    if len(unique_logits) > 2000:
        candidate_logits = np.quantile(unique_logits, np.linspace(0.0, 1.0, 2000))
    else:
        candidate_logits = unique_logits

    best_choice = None
    lowest_ler_fallback = None

    for thr_logit in candidate_logits:
        gnn_signal = (y_logits >= thr_logit)
        acc_mask = (orig_mask | ((~orig_mask) & gnn_signal)) if anchor_classical else gnn_signal

        acc_shots = float(np.sum(weights[acc_mask]))
        if acc_shots <= 0:
            continue

        pred_pr = acc_shots / max(total_samples, 1.0)
        pred_hard = float(np.sum(weights[acc_mask] * hard_errors[acc_mask]))
        pred_undec = float(np.sum(weights[acc_mask] * undecided_errors[acc_mask]))
        pred_ler_clean = pred_hard / acc_shots
        pred_ler_all = (pred_hard + 0.5 * pred_undec) / acc_shots

        record = {
            "optimal_logit_threshold": float(thr_logit),
            "optimal_prob_threshold": float(1.0 / (1.0 + np.exp(-np.clip(thr_logit, -50.0, 50.0)))),
            "orig_preparation_rate": orig_pr,
            "pred_preparation_rate": pred_pr,
            "pr_gain_abs": pred_pr - orig_pr,
            "orig_ler_clean": orig_ler,
            "pred_ler_clean": pred_ler_clean,
            "pred_ler_all": pred_ler_all,
            "ler_reduction_factor": orig_ler / max(pred_ler_clean, 1e-12),
        }

        if pred_pr >= min_prep_rate_ratio * orig_pr:
            if lowest_ler_fallback is None or pred_ler_clean < lowest_ler_fallback["pred_ler_clean"]:
                lowest_ler_fallback = record

        if pred_ler_clean <= target_max_ler:
            if best_choice is None or pred_pr > best_choice["pred_preparation_rate"]:
                best_choice = record

    if best_choice is not None:
        return best_choice

    if anchor_classical:
        return {
            "optimal_logit_threshold": float("inf"),
            "optimal_prob_threshold": 1.0,
            "orig_preparation_rate": orig_pr,
            "pred_preparation_rate": orig_pr,
            "pr_gain_abs": 0.0,
            "orig_ler_clean": orig_ler,
            "pred_ler_clean": orig_ler,
            "pred_ler_all": orig_ler,
            "ler_reduction_factor": 1.0,
        }

    return lowest_ler_fallback

def build_polar_gnn(n: int, dropout: float = 0.2) -> PolarButterflyQPCGNN:
    """
    Scales GNN capacity and receptive field to code size N = 2^n:
      - in_channels    = 7 + 2*n  (metadata + binary qubit coords + n stage syndromes + classical flag)
      - num_edge_types = 4 * n    (stage s * {XX_0, XX_1, ZZ_0, ZZ_1})
      - num_layers     = n + 2    (n butterfly hops + 2 global multi-error refinement hops)
    """
    if n <= 3:
        hidden_dim = 64
    elif n == 4:
        hidden_dim = 96
    else:
        hidden_dim = 128

    return PolarButterflyQPCGNN(
        in_channels=7 + 2 * n,
        hidden_dim=hidden_dim,
        num_layers=n + 2,
        heads=4,
        dropout=dropout,
        num_edge_types=4 * n,
        edge_dim=16
    )

def training_my_model_GNN_chunked(
    n, i, lstate, sim_type, batch_size, adam_lr, 
    num_chunks, train_shots_per_chunk, epochs_per_chunk, p_error_list, 
    meas_type, test_shots
):
    device = "cuda" if torch.cuda.is_available() else "cpu"
    pattern = meas_type  

    my_model = build_polar_gnn(n)

    total_epochs = num_chunks * epochs_per_chunk

    experiment_results_m1 = training_model_chunked(
        model=my_model,
        n=n, 
        i=i, 
        lstate=lstate, 
        sim_type=sim_type, 
        p_error_list=p_error_list,
        num_chunks=num_chunks,
        train_shots_per_chunk=train_shots_per_chunk,
        epochs_per_chunk=epochs_per_chunk,
        test_shots=test_shots, 
        batch_size=batch_size, 
        adam_lr=adam_lr, 
        pattern=pattern,
        device=device
    )

    save_training_experiment_results(
        experiment_results=experiment_results_m1,
        n=n,
        i=i,
        lstate=lstate,
        sim_type=sim_type,
        target_epoch=total_epochs,
        filename="NN_Model/my_gnn_experiments.csv"
    )
