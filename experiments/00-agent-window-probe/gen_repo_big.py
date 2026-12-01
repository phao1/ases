"""Generate the ~32K-token stress repo (7 files, one SECRET_PARTn each; expected sum 4060)."""
import random, os, sys
out = sys.argv[1] if len(sys.argv) > 1 else "repo_big"
os.makedirs(out, exist_ok=True); random.seed(7)
words = "alpha beta gamma delta omega sigma kappa theta lambda zeta".split(); total = 0
for i in range(7):
    secret = random.randint(100, 999); total += secret; pos = random.randint(40, 140)
    lines = [f'"""Module part{i}: utilities."""']
    for j in range(150):
        n = f"{random.choice(words)}_{random.choice(words)}_{j}"
        lines.append(f"def {n}(x, y):\n    \"\"\"Compute {n} for {random.choice(words)} inputs.\"\"\"\n    return (x * {random.randint(2,99)} + y) % {random.randint(100,999)}\n")
        if j == pos: lines.append(f"SECRET_PART{i} = {secret}\n")
    open(f"{out}/part{i}.py", "w").write("\n".join(lines))
print("expected_sum", total)
