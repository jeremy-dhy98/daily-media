# Number Guessing Game (Beginner project) - code up to Part 4 of 4

# ===== RECAP: built in Part 1 =====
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

# ===== RECAP: built in Part 2 =====
# Number Guessing Game - Part 2: loop until the player wins
simulated_guesses = [10, 15, 12, 11, 7]   # replace with input() later
secret_number = random.randint(1, 20)           # a fresh secret for round 1

round1_attempts = 0
guess_index = 0
won = False

while not won and guess_index < len(simulated_guesses):
    guess = simulated_guesses[guess_index]
    guess_index += 1
    round1_attempts += 1

    if guess == secret_number:
        print(f"Guess {round1_attempts}: {guess} -> Correct!")
        won = True
    elif guess < secret_number:
        print(f"Guess {round1_attempts}: {guess} -> Too low")
    else:
        print(f"Guess {round1_attempts}: {guess} -> Too high")

print(f"Round 1 finished in {round1_attempts} attempt(s).")

# ===== RECAP: built in Part 3 =====
# Number Guessing Game - Part 3: attempt limit, history and hints
max_attempts = 4
secret_number = random.randint(1, 20)           # a fresh secret for round 2
round2_guesses = [2, 19, 17, 14, 8, 6]          # simulated player guesses
guess_history = []
round2_attempts = 0

for guess in round2_guesses:
    if round2_attempts == max_attempts:
        print("No attempts left!")
        break

    round2_attempts += 1
    guess_history.append(guess)

    if guess == secret_number:
        print(f"Guess {round2_attempts}: {guess} -> Correct!")
        break
    elif abs(guess - secret_number) <= 2:
        print(f"Guess {round2_attempts}: {guess} -> Very close!")
    elif guess < secret_number:
        print(f"Guess {round2_attempts}: {guess} -> Too low")
    else:
        print(f"Guess {round2_attempts}: {guess} -> Too high")

print(f"Your guesses: {guess_history}")
print(f"The secret number was {secret_number}")

# ===== NEW IN PART 4 (today's code) =====
# Number Guessing Game - Part 4: difficulty levels and score board
levels = {
    "easy":   {"max_number": 10,  "attempts": 6},
    "medium": {"max_number": 50,  "attempts": 8},
    "hard":   {"max_number": 100, "attempts": 10},
}

print("Difficulty levels")
for name, settings in levels.items():
    print(f"  {name:<7} 1-{settings['max_number']:<4} {settings['attempts']} attempts")

scores = [round1_attempts, round2_attempts]
print("\nScore board")
print(f"  Best:    {min(scores)} attempts")
print(f"  Worst:   {max(scores)} attempts")
print(f"  Average: {sum(scores) / len(scores):.1f} attempts")
