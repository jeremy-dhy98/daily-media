# Restaurant Tips Analysis (Data analysis project) - code up to Part 2 of 5

# ===== RECAP: built in Part 1 =====
# Tips Analysis - Part 1: load and inspect the data
import pandas as pd
import seaborn as sns

tips = sns.load_dataset("tips")

print("Shape:", tips.shape)
print(tips.head())
print()
tips.info()
print()
print(tips.describe())

# ===== NEW IN PART 2 (today's code) =====
# Tips Analysis - Part 2: data quality and new columns
print("\nMissing values per column:")
print(tips.isna().sum())

duplicate_rows = tips.duplicated().sum()
print(f"\nDuplicate rows: {duplicate_rows}")
tips = tips.drop_duplicates().reset_index(drop=True)

tips["tip_pct"] = (tips["tip"] / tips["total_bill"] * 100).round(1)
tips["party_size"] = pd.cut(tips["size"], bins=[0, 2, 4, 6], labels=["small", "medium", "large"])

print(tips[["total_bill", "tip", "tip_pct", "party_size"]].head())
