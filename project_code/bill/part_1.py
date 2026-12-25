# Bill Splitter (Beginner project) - code up to Part 1 of 3

# ===== NEW IN PART 1 (today's code) =====
# Bill Splitter - Part 1: read the bill and calculate the tip
# On your computer you would use input(). Here we simulate what the user types.
bill_text = "86.50"       # what input("Bill amount: ") would return
tip_text = "15"           # what input("Tip percent: ") would return

bill = float(bill_text)
tip_percent = float(tip_text)

tip_amount = bill * tip_percent / 100
total = bill + tip_amount

print(f"Bill:  {bill:.2f}")
print(f"Tip ({tip_percent:.0f}%): {tip_amount:.2f}")
print(f"Total: {total:.2f}")
