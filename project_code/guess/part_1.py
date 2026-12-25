# Number Guessing Game (Beginner project) - code up to Part 1 of 4

# ===== NEW IN PART 1 (today's code) =====
# Number Guessing Game - Part 1: secret number and one guess
import random

random.seed(2026)                       # makes this demo repeatable
secret_number = random.randint(1, 20)   # computer picks a number from 1 to 20

guess = 10                              # simulated: int(input("Your guess: "))

if guess == secret_number:
    print("Correct!")
elif guess < secret_number:
    print("Too low")
else:
    print("Too high")

print(f"(The secret number was {secret_number})")
