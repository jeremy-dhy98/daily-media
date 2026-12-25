# Restaurant Tips Analysis (Data analysis project) - code up to Part 5 of 5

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

# ===== RECAP: built in Part 3 =====
# Tips Analysis - Part 3: find patterns with groupby and pivot tables
by_day = tips.groupby("day", observed=True)["tip_pct"].mean().round(2)
by_time = tips.groupby("time", observed=True)["tip_pct"].mean().round(2)
by_smoker = tips.groupby("smoker", observed=True)["tip_pct"].mean().round(2)

print("Average tip % by day:\n", by_day)
print("\nAverage tip % by time:\n", by_time)
print("\nAverage tip % by smoker:\n", by_smoker)

pivot = tips.pivot_table(values="tip_pct", index="day", columns="time", aggfunc="mean", observed=True).round(2)
print("\nPivot table (day x time):\n", pivot)

# ===== RECAP: built in Part 4 =====
# Tips Analysis - Part 4: key findings and export
correlation = tips["tip"].corr(tips["total_bill"])
best_day = by_day.idxmax()
best_time = by_time.idxmax()

print("\nKEY FINDINGS")
print(f"1. Tip and total bill are strongly related (correlation {correlation:.2f}).")
print(f"2. {best_day} has the highest average tip percentage ({by_day.max()}%).")
print(f"3. {best_time} meals tip {by_time.max()}% on average.")

summary = by_day.reset_index().rename(columns={"tip_pct": "avg_tip_pct"})
summary.to_csv("tips_summary_demo.csv", index=False)
print("\nSaved tips_summary_demo.csv")

# ===== NEW IN PART 5 (today's code) =====
# Tips Analysis - Part 5: the final dashboard
import matplotlib.pyplot as plt

fig, axes = plt.subplots(2, 2, figsize=(12, 9))

sns.histplot(tips["tip_pct"], bins=20, ax=axes[0, 0])
axes[0, 0].set_title("How much do people tip? (%)")

sns.boxplot(data=tips, x="day", y="tip_pct", ax=axes[0, 1])
axes[0, 1].set_title("Tip % by day")

sns.scatterplot(data=tips, x="total_bill", y="tip", hue="time", ax=axes[1, 0])
axes[1, 0].set_title("Tip vs total bill")

sns.heatmap(pivot, annot=True, fmt=".1f", cmap="YlGnBu", ax=axes[1, 1])
axes[1, 1].set_title("Average tip % (day x time)")

plt.tight_layout()
plt.show()
