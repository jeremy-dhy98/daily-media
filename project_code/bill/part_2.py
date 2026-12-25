# Bill Splitter (Beginner project) - code up to Part 2 of 3

# ===== RECAP: built in Part 1 =====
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

# ===== NEW IN PART 2 (today's code) =====
# Bill Splitter - Part 2: pick the tip from the service rating
service_rating = "great"  # try "great", "good" or anything else

if service_rating == "great":
    suggested_tip = 20
elif service_rating == "good":
    suggested_tip = 15
else:
    suggested_tip = 10

if bill <= 0:
    print("The bill must be more than zero.")
else:
    suggested_total = bill * (1 + suggested_tip / 100)
    print(f"Service '{service_rating}' -> suggested tip {suggested_tip}%")
    print(f"Suggested total: {suggested_total:.2f}")
