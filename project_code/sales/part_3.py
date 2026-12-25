# Sales Data Analysis (Data analysis project) - code up to Part 3 of 4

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

# ===== NEW IN PART 3 (today's code) =====
# Sales Analysis - Part 3: merge, revenue and filtering
data = sales.merge(products, on="product_id", how="left")
data["revenue"] = data["qty"] * data["price"]
data["month"] = data["date"].dt.month

big_orders = data.query("revenue > 100").sort_values("revenue", ascending=False)
print(f"{len(data)} orders, {len(big_orders)} with revenue above 100")
print(big_orders[["order_id", "name", "qty", "revenue"]].head())
