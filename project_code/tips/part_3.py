# Restaurant Tips Analysis (Data analysis project) - code up to Part 3 of 5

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

# ===== RECAP: built in Part 2 =====
# Tips Analysis - Part 2: data quality and new columns
print("\nMissing values per column:")
print(tips.isna().sum())

duplicate_rows = tips.duplicated().sum()
print(f"\nDuplicate rows: {duplicate_rows}")
tips = tips.drop_duplicates().reset_index(drop=True)

tips["tip_pct"] = (tips["tip"] / tips["total_bill"] * 100).round(1)
tips["party_size"] = pd.cut(tips["size"], bins=[0, 2, 4, 6], labels=["small", "medium", "large"])

print(tips[["total_bill", "tip", "tip_pct", "party_size"]].head())

# ===== NEW IN PART 3 (today's code) =====
# Tips Analysis - Part 3: find patterns with groupby and pivot tables
by_day = tips.groupby("day", observed=True)["tip_pct"].mean().round(2)
by_time = tips.groupby("time", observed=True)["tip_pct"].mean().round(2)
by_smoker = tips.groupby("smoker", observed=True)["tip_pct"].mean().round(2)

print("Average tip % by day:\n", by_day)
print("\nAverage tip % by time:\n", by_time)
print("\nAverage tip % by smoker:\n", by_smoker)

pivot = tips.pivot_table(values="tip_pct", index="day", columns="time", aggfunc="mean", observed=True).round(2)
print("\nPivot table (day x time):\n", pivot)
