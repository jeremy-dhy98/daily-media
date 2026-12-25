# Password Strength Checker (Beginner project) - code up to Part 2 of 3

# ===== RECAP: built in Part 1 =====
# Password Strength Checker - Part 1: length check
password = "Python2026!"      # simulated: input("Choose a password: ")
min_length = 8

length_ok = len(password) >= min_length
print(f"Password length: {len(password)}")
print(f"Long enough ({min_length}+ characters): {length_ok}")

# ===== NEW IN PART 2 (today's code) =====
# Password Strength Checker - Part 2: look at every character
upper_count = 0
lower_count = 0
digit_count = 0
symbol_count = 0

for char in password:
    if char.isupper():
        upper_count += 1
    elif char.islower():
        lower_count += 1
    elif char.isdigit():
        digit_count += 1
    elif not char.isalnum():
        symbol_count += 1

print(f"Uppercase: {upper_count}")
print(f"Lowercase: {lower_count}")
print(f"Digits:    {digit_count}")
print(f"Symbols:   {symbol_count}")
