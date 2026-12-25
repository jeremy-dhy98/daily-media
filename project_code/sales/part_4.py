# Sales Data Analysis (Data analysis project) - code up to Part 4 of 4

# ===== RECAP: built in Part 1 =====
# Sales Analysis - Part 1: build and inspect messy data
import numpy as np
import pandas as pd

rng = np.random.default_rng(42)

products = pd.DataFrame({
    "product_id": [1, 2, 3, 4, 5],
    "name": ["Notebook", "Pen Pack", "Backpack", "Desk Lamp", "Headphones"],
    "price": [4.5, 3.0, 29.0, 18.5, 45.0],
    "category": ["Stationery", "Stationery", "Bags", "Home", "Electronics"],
})

n = 24
sales = pd.DataFrame({
    "order_id": range(1001, 1001 + n),
    "date": pd.date_range("2026-01-05", periods=n, freq="9D").strftime("%Y-%m-%d"),
    "product_id": rng.integers(1, 6, size=n),
    "qty": rng.integers(1, 9, size=n).astype(float),
    "region": rng.choice(["north", " South", "EAST", "west "], size=n),
})
sales.loc[[3, 11], "qty"] = np.nan                                # missing quantities
sales = pd.concat([sales, sales.iloc[[5]]], ignore_index=True)    # one duplicated order

print(sales.head())
print()
sales.info()
print()
print("Missing values:")
print(sales.isna().sum())
print("Duplicate rows:", sales.duplicated().sum())

# ===== RECAP: built in Part 2 =====
# Sales Analysis - Part 2: clean the data
sales = sales.drop_duplicates().reset_index(drop=True)
sales["region"] = sales["region"].str.strip().str.title()
sales["qty"] = sales["qty"].fillna(sales["qty"].median()).astype(int)
sales["date"] = pd.to_datetime(sales["date"])

print(sales.dtypes)
print()
print(sales["region"].value_counts())
print("Missing values left:", sales.isna().sum().sum())

# ===== RECAP: built in Part 3 =====
# Sales Analysis - Part 3: merge, revenue and filtering
data = sales.merge(products, on="product_id", how="left")
data["revenue"] = data["qty"] * data["price"]
data["month"] = data["date"].dt.month

big_orders = data.query("revenue > 100").sort_values("revenue", ascending=False)
print(f"{len(data)} orders, {len(big_orders)} with revenue above 100")
print(big_orders[["order_id", "name", "qty", "revenue"]].head())

# ===== NEW IN PART 4 (today's code) =====
# Sales Analysis - Part 4: insights, export and charts
by_category = data.groupby("category")["revenue"].sum().sort_values(ascending=False)
by_region = data.groupby("region")["revenue"].sum().round(2)
by_month = data.groupby("month")["revenue"].sum().round(2)
pivot = data.pivot_table(values="revenue", index="category", columns="region",
                         aggfunc="sum", fill_value=0).round(0)

print("Revenue by category:")
print(by_category)
print("\nRevenue by month:")
print(by_month)
print("\nCategory x region:")
print(pivot)

print("\nKEY FINDINGS")
print(f"1. {by_category.idxmax()} earns the most ({by_category.max():.0f}).")
print(f"2. {by_region.idxmax()} is the strongest region ({by_region.max():.0f}).")
print(f"3. Best month: {by_month.idxmax()} ({by_month.max():.0f}).")

data.to_csv("sales_clean_demo.csv", index=False)
print("\nSaved sales_clean_demo.csv")

import matplotlib.pyplot as plt

fig, axes = plt.subplots(1, 2, figsize=(12, 5))
by_category.plot(kind="bar", ax=axes[0], title="Revenue by category")
by_region.plot(kind="bar", ax=axes[1], title="Revenue by region")
plt.tight_layout()
plt.show()
