# Restaurant Tips Analysis (Data analysis project) - code up to Part 1 of 5

# ===== NEW IN PART 1 (today's code) =====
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
